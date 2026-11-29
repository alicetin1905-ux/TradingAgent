"""Agent 1 - Chart Agent.

Bestudeert continu de 1m, 5m, 15m, 30m, 1h, 4h, 1D en 1W grafieken en beslist zelf
of er een trade-kans is. Levert een signaal (richting, entry, SL, TP, zekerheid) aan
de Execution Agent. Voert zelf GEEN orders uit.

Stappen:
  1. per timeframe: trend (EMA20/50/200), momentum (MACD + RSI), mean-reversion (RSI/Bollinger)
  2. confluence = gewogen som over de timeframes (+ futures- en nieuws-sentiment)
  3. marktregime:  trend      -> met de trend mee, instappen op een terugval naar EMA20(15m)
                   zijwaarts  -> terug naar het midden: short aan de bovenkant van de band,
                                 long aan de onderkant, doel = middenband
                   chaos      -> geen trade
  4. prijsniveaus (high/low van gisteren, weekopening, ronde getallen) bepalen waar het doel
     net vóór ligt en waar de stop net voorbij ligt
  5. geen nieuwe trades rond groot macro-nieuws (FOMC, CPI, banencijfers)
  6. geschatte liquidatieclusters: entry net voorbij een cluster tegen de richting in (instappen
     op de "sweep"), stop voorbij een cluster, doel net vóór een cluster in de trade-richting

`analyze` verzamelt alle gegevens in een snapshot; `decide` neemt op basis daarvan de
beslissing. Zo kan de Review Agent een oude beslissing later opnieuw doorrekenen met
andere parameters.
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


def _f(v, nd: int | None = None):
    if not _ok(v):
        return None
    return round(float(v), nd) if nd is not None else float(v)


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
    partial_fraction: float | None = None
    trail_r: float | None = None
    forced: bool = False
    regime: str | None = None      # trend / zijwaarts / chaos / neutraal
    entry_mode: str = "direct"     # direct / pullback / zijwaarts
    entry_timeout_min: int | None = None
    risk_factor: float = 1.0       # < 1 = kleinere positie (bv. momentum-uitbraak)
    reasons: list[str] = field(default_factory=list)
    snapshot: dict = field(default_factory=dict)

    @property
    def actionable(self) -> bool:
        return self.direction in ("long", "short") and self.entry is not None

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


def combine_score(tf: dict, p: StrategyParams) -> float:
    """Score van één timeframe uit zijn onderdelen (zo ook later opnieuw te berekenen)."""
    wsum = p.w_trend + p.w_momentum + p.w_meanrev
    score = (p.w_trend * tf["trend"] + p.w_momentum * tf["momentum"] + p.w_meanrev * tf["meanrev"]) / wsum
    if tf.get("vol_ratio") is not None:
        score *= 0.85 + 0.15 * min(2.0, tf["vol_ratio"])
    return round(_clip(score), 4)


class ChartAgent:
    def __init__(self, params: StrategyParams):
        self.params = params
        self.outlook_targets: list[dict] = []     # lange-termijnvisie (alleen voor segmenten)
        self.outlook_horizon = 90.0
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
        tf = {
            "trend": round(trend, 3), "momentum": round(momentum, 3), "meanrev": round(_clip(meanrev), 3),
            "vol_ratio": _f(row["vol_ratio"], 3), "close": float(c),
            "rsi": _f(row["rsi"], 2), "adx": _f(row["adx"], 2), "atr": _f(row["atr"]),
            "atr_pct": _f(row["atr_pct"], 4), "atr_rank": _f(row.get("atr_rank"), 3),
            "swing_high": _f(row["swing_high"]), "swing_low": _f(row["swing_low"]),
            "ema20": _f(e20), "bb_mid": _f(row.get("bb_mid")), "bb_pctb": _f(row["bb_pctb"], 3),
            "bb_width": _f(row.get("bb_width"), 3),
        }
        tf["score"] = combine_score(tf, self.params)
        return tf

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

    # ----------------------------------------------------- prijsniveaus
    @staticmethod
    def key_levels(frames: dict[str, pd.DataFrame], price: float) -> list[dict]:
        levels = []
        d1 = frames.get("1d")
        if d1 is not None and len(d1):
            levels += [{"name": "high gisteren", "price": float(d1["high"].iloc[-1])},
                       {"name": "low gisteren", "price": float(d1["low"].iloc[-1])}]
        w1 = frames.get("1w")
        if w1 is not None and len(w1):
            levels.append({"name": "weekopening", "price": float(w1["close"].iloc[-1])})
        step = 1000.0
        base = math.floor(price / step) * step
        levels += [{"name": f"rond {base:,.0f}".replace(",", "."), "price": base, "kind": "rond"},
                   {"name": f"rond {base + step:,.0f}".replace(",", "."), "price": base + step, "kind": "rond"}]
        return levels

    # ------------------------------------------------------------ regime
    def regime(self, snap: dict) -> dict:
        p = self.params
        h1, h4 = snap.get("1h", {}), snap.get("4h", {})
        adx1, adx4, rank = h1.get("adx"), h4.get("adx"), h1.get("atr_rank")
        if rank is not None and rank >= p.chaos_atr_pctile:
            name = "chaos"
        elif adx1 is not None and (adx1 >= p.trend_adx or (adx4 is not None and adx4 >= p.trend_adx + 3
                                                            and abs(h4.get("trend", 0)) >= 0.99)):
            name = "trend"
        elif adx1 is not None and adx1 < p.range_adx and (adx4 is None or adx4 < p.trend_adx + 3):
            name = "zijwaarts"
        else:
            name = "neutraal"
        return {"name": name, "adx_1h": adx1, "adx_4h": adx4, "atr_rank_1h": rank,
                "bb_width_1h": h1.get("bb_width")}

    # ----------------------------------------------------------- analyse
    def analyze(self, frames: dict[str, pd.DataFrame], now_ms: int, price: float | None = None,
                threshold: float | None = None, relaxed: bool = False, last_call: bool = False,
                futures: dict | None = None, news: dict | None = None, blackout: dict | None = None,
                forced: bool = False, liquidity: dict | None = None) -> Signal:
        """Verzamelt alle gegevens in een snapshot en laat `decide` beslissen.

        threshold: overschrijft de entry-drempel (dagminimum-fallback)
        relaxed:   versoepelt agreement en ADX-filter (dagminimum-fallback)
        last_call: laatste kans op de dag (richting volstaat; HTF-trend- en volatiliteitsfilter blijven)
        blackout:  komend/net geweest macro-event -> geen nieuwe trade
        """
        snap: dict[str, dict] = {}
        for tf in TIMEFRAMES:
            df = frames.get(tf)
            if df is None or len(df) < 30:
                continue
            snap[tf] = self.score_timeframe(self._last_row(tf, df))
        snapshot: dict = {"timeframes": snap}
        if {"5m", "15m", "1h", "4h"}.issubset(snap):
            px = float(price if price is not None else snap.get("1m", snap["5m"])["close"])
            snapshot["price"] = px
            snapshot["regime"] = self.regime(snap)
            snapshot["levels"] = self.key_levels(frames, px)
            fut = self.futures_score(futures, frames) if futures else None
            if fut and fut["parts"]:
                snapshot["futures"] = fut
            if news and news.get("count"):
                snapshot["news"] = {k: news[k] for k in ("score", "count", "bullish", "bearish", "neutraal")}
            if blackout:
                snapshot["blackout"] = blackout
            if liquidity and liquidity.get("clusters"):
                snapshot["liquidity"] = liquidity
        return self.decide(snapshot, now_ms, threshold=threshold, relaxed=relaxed, last_call=last_call, forced=forced)

    # ------------------------------------------------------------ decide
    def decide(self, snapshot: dict, now_ms: int, threshold: float | None = None, relaxed: bool = False,
               last_call: bool = False, params: StrategyParams | None = None, forced: bool = False) -> Signal:
        """De beslissing op basis van een snapshot. `params` overschrijft de huidige parameters
        (gebruikt door de Review Agent om een aanpassing eerst door te rekenen)."""
        p = params or self.params
        snap = snapshot.get("timeframes", {})
        sig = Signal(ts=now_ms, direction="none", snapshot=snapshot, forced=forced)
        if not {"5m", "15m", "1h", "4h"}.issubset(snap) or "price" not in snapshot:
            sig.reasons.append("onvoldoende data")
            return sig

        scores = {tf: combine_score(d, p) for tf, d in snap.items()}
        for tf in snap:
            snap[tf]["score"] = scores[tf]
        weights = {tf: p.tf_weights.get(tf, 0) for tf in snap}
        wtotal = sum(weights.values()) or 1.0
        confluence = sum(weights[tf] * scores[tf] for tf in snap) / wtotal
        fut, news = snapshot.get("futures"), snapshot.get("news")
        if fut:
            confluence = (1 - p.w_futures) * confluence + p.w_futures * fut["score"]
        if news:
            confluence = (1 - p.w_news) * confluence + p.w_news * max(-1.0, min(1.0, news["score"] * 2))

        reg = (snapshot.get("regime") or {}).get("name", "neutraal")
        sig.regime = reg
        price = snapshot["price"]
        atr15 = snap["15m"]["atr"] or snap["5m"]["atr"]
        thr = p.entry_threshold if threshold is None else threshold
        relaxed = relaxed or last_call
        if last_call:
            thr = min(thr, 0.05)
        snapshot.update(weights=weights, params=p.to_dict(), threshold=round(thr, 4), relaxed=relaxed,
                        last_call=last_call)
        reasons = sig.reasons

        # ---- richting: zijwaartse markt = terug naar het midden, anders met de confluence mee
        mode = "trend"
        if reg == "zijwaarts" and p.range_enabled:
            m15, h1 = snap["15m"], snap["1h"]
            b15 = m15.get("bb_pctb")
            if b15 is not None and b15 >= p.range_band and (m15.get("rsi") or 50) > 60:
                direction, mode = "short", "zijwaarts"
            elif b15 is not None and b15 <= 1 - p.range_band and (m15.get("rsi") or 50) < 40:
                direction, mode = "long", "zijwaarts"
            else:
                direction = "long" if confluence > 0 else "short"
        else:
            direction = "long" if confluence > 0 else "short"
        sgn = 1 if direction == "long" else -1
        agreement = sum(weights[tf] for tf in snap if scores[tf] * sgn > 0.05) / wtotal
        if mode == "zijwaarts":   # zekerheid uit hoe ver de prijs buiten de band zit
            ext = abs((snap["15m"]["bb_pctb"] or 0.5) - 0.5) * 2
            confidence = min(1.0, 0.25 + 0.5 * (ext - p.range_band))
        else:
            confidence = abs(confluence) * (0.5 + 0.5 * agreement)
        sig.confluence, sig.agreement, sig.confidence = round(confluence, 4), round(agreement, 4), round(confidence, 4)
        snapshot.update(confluence=sig.confluence, agreement=sig.agreement, mode=mode)

        # ---- filters
        bo = snapshot.get("blackout")
        if bo:
            reasons.append(f"macro-blackout: {bo.get('title')} ({bo.get('when')})")
        if reg == "chaos":
            reasons.append("marktregime chaos (extreme volatiliteit) - geen trade")
        atr5 = snap["5m"]["atr_pct"]
        if atr5 is not None and atr5 > p.max_entry_atr_pct_5m:
            reasons.append(f"volatiliteit ATR(5m) {atr5:.2f}% te hoog")
        hard = len(reasons)
        if mode == "trend":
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
            for tf in (() if last_call else ("15m", "1h")):
                r = snap[tf]["rsi"]
                if r is not None and ((sgn > 0 and r > p.overextended_rsi) or (sgn < 0 and r < 100 - p.overextended_rsi)):
                    reasons.append(f"overextended: RSI({tf}) {r:.1f}")
        else:
            if "1d" in snap and snap["1d"]["trend"] * sgn <= -0.99:
                reasons.append("zijwaarts signaal tegen een sterke dagtrend in")
        # ---- momentum-uitbraak: trend-setup afgewezen, maar 5m-1h trekken hard + net gebroken niveau
        mom = None
        if mode == "trend" and reasons and not hard and p.momentum_enabled and not last_call:
            mom = self._momentum(snap, scores, snapshot, price, p)
            if mom:
                direction, sgn, mode = mom["direction"], mom["sgn"], "momentum"
                snapshot["momentum"] = {**mom, "trend_afgewezen": list(reasons)}
                del reasons[:]
                snapshot["mode"] = mode
        from ..outlook import alignment, outlook_view
        view = outlook_view(self.outlook_targets, now_ms, price, self.outlook_horizon) if self.outlook_targets else None
        if view:
            snapshot["outlook"] = view
        snapshot["visie"] = alignment(view, direction)
        blocked = self.blocked_segment(p, direction, mode, reg, now_ms, sig.forced, snapshot["visie"])
        if blocked:
            reasons.append(f"segment geblokkeerd door Review Agent: {blocked}")
        if reasons:
            return sig

        # ---- entry
        entry, entry_mode, timeout = price, "direct", None
        if mode == "zijwaarts":
            entry_mode = "zijwaarts"
        elif mode == "momentum":
            entry_mode = "momentum"
        elif p.pullback_enabled and not last_call:
            ema = snap["15m"].get("ema20")
            if ema is not None and atr15:
                gap = sgn * (price - ema)               # >0: prijs ligt al voorbij de EMA in trade-richting
                if 0 < gap <= p.pullback_max_atr * atr15:
                    entry = ema + sgn * 0.1 * atr15     # net boven (long) / onder (short) de EMA
                elif gap > p.pullback_max_atr * atr15:
                    entry = price - sgn * p.pullback_atr * atr15
                if abs(entry - price) > 0.05 * atr15:
                    entry_mode, timeout = "pullback", int(p.pullback_timeout_minutes)
                else:
                    entry = price

        # ---- liquidatieclusters (1): groot cluster vlak tegen de richting in -> instappen op de sweep
        liq_adj: list[str] = []
        strong = [c for c in (snapshot.get("liquidity") or {}).get("clusters", [])
                  if c["strength"] >= p.liq_strong] if p.use_liquidity else []
        against = "long" if sgn > 0 else "short"     # long-trade: long-liquidaties liggen eronder
        with_dir = "short" if sgn > 0 else "long"    # long-trade: short-liquidaties erboven trekken aan
        if mode == "trend" and not last_call:
            for c in sorted(strong, key=lambda c: abs(c["price"] - entry)):
                d = sgn * (entry - c["price"])
                if c["side"] == against and 0 < d <= p.liq_sweep_atr * atr15:
                    entry = c["price"] - sgn * 0.1 * atr15
                    entry_mode, timeout = "sweep", int(p.pullback_timeout_minutes)
                    liq_adj.append(f"entry net voorbij {c['side']}-liquidaties {c['price']:,.0f}")
                    break

        # ---- stop
        if mode == "momentum":
            lvp = mom.get("level_price")
            sl = (lvp - sgn * 0.3 * atr15) if lvp is not None else entry - sgn * p.mom_sl_atr * atr15
            d = abs(entry - sl)
            if d < 0.8 * atr15 or d > 2.5 * atr15:    # te krap of te ruim: standaardafstand
                sl = entry - sgn * p.mom_sl_atr * atr15
        elif mode == "zijwaarts":
            ext = snap["15m"]["swing_high"] if sgn < 0 else snap["15m"]["swing_low"]
            sl = (ext if ext is not None else entry) - sgn * 0.3 * atr15
            if abs(entry - sl) < atr15:
                sl = entry - sgn * atr15
        else:
            sl_dist = p.sl_atr_mult * atr15
            sl = entry - sgn * sl_dist
            swing = snap["15m"]["swing_low"] if sgn > 0 else snap["15m"]["swing_high"]
            if swing is not None and sgn * (entry - swing) > 0 and abs(entry - swing) < 2 * sl_dist:
                sl = min(sl, swing - 0.1 * atr15) if sgn > 0 else max(sl, swing + 0.1 * atr15)
        # ---- liquidatieclusters (2): cluster tussen entry en stop -> stop er voorbij (max 1,6x risico)
        for c in (strong if mode != "momentum" else []):
            if c["side"] != against or sgn * (entry - c["price"]) <= 0:
                continue
            if sgn * (sl - c["price"]) >= -0.3 * atr15:       # cluster ligt binnen of vlak bij de stop
                new_sl = c["price"] - sgn * 0.3 * atr15
                if sgn * (sl - new_sl) > 0 and abs(entry - new_sl) <= 1.6 * abs(entry - sl):
                    sl = new_sl
                    liq_adj.append(f"stop voorbij {c['side']}-liquidaties {c['price']:,.0f}")
        risk = abs(entry - sl)

        # ---- doel
        if mode == "zijwaarts":
            mid = snap["15m"].get("bb_mid") or entry + sgn * 1.5 * risk
            tp = mid if sgn * (mid - entry) > 0 else entry + sgn * 1.5 * risk
        elif mode == "momentum":
            tp = entry + sgn * p.mom_rr * risk
        else:
            tp = entry + sgn * p.reward_risk * risk

        # ---- prijsniveaus
        lv = []
        if p.use_levels:
            for L in snapshot.get("levels", []):
                d = sgn * (L["price"] - entry)
                major = L.get("kind") != "rond" and not L["name"].startswith("rond")   # ronde getallen: alleen voor de stop
                if major and 0 < d < p.level_min_r * risk and mode in ("trend", "momentum"):
                    reasons.append(f"{L['name']} ({L['price']:,.0f}) ligt vlak voor de entry")
                    return sig
                if major and 0 < d and sgn * (tp - L["price"]) > 0 and d >= p.level_min_r * risk:
                    new_tp = L["price"] - sgn * 0.1 * atr15
                    if sgn * (tp - new_tp) > 0:
                        tp = new_tp
                        lv.append(f"doel vóór {L['name']}")
                beyond = sgn * (sl - L["price"])        # >0: niveau ligt tussen stop en entry
                if 0 < beyond <= 0.5 * atr15:
                    sl = L["price"] - sgn * 0.1 * atr15
                    lv.append(f"stop voorbij {L['name']}")
        snapshot["level_adjustments"] = lv

        # ---- liquidatieclusters (3): doel net vóór het eerste grote cluster in de trade-richting
        for c in sorted(strong, key=lambda c: sgn * (c["price"] - entry)):
            d = sgn * (c["price"] - entry)
            if c["side"] == with_dir and risk <= d <= 1.5 * p.reward_risk * risk:
                tp = c["price"] - sgn * 0.1 * atr15
                liq_adj.append(f"doel vóór {c['side']}-liquidaties {c['price']:,.0f}")
                break
        snapshot["liq_adjustments"] = liq_adj

        sig.direction = direction
        sig.entry, sig.stop_loss, sig.take_profit = round(entry, 2), round(sl, 2), round(tp, 2)
        sig.breakeven_at_r = p.breakeven_at_r
        sig.partial_fraction, sig.trail_r = p.partial_fraction, p.trail_r
        sig.entry_mode, sig.entry_timeout_min = entry_mode, timeout
        if mode == "momentum":
            sig.risk_factor = p.mom_risk_factor
        snapshot.update(entry_mode=entry_mode, entry=sig.entry, stop_loss=sig.stop_loss, take_profit=sig.take_profit)
        reasons.append(f"{direction} ({reg}, {entry_mode}) confluence {confluence:+.3f}, agreement {agreement:.2f}"
                       + (f"; {', '.join(lv + liq_adj)}" if lv or liq_adj else ""))
        return sig

    # -------------------------------------------------- momentum-uitbraak
    @staticmethod
    def _momentum(snap: dict, scores: dict, snapshot: dict, price: float, p: StrategyParams) -> dict | None:
        ltf = [tf for tf in ("5m", "15m", "30m", "1h") if tf in scores]
        if len(ltf) < 4:
            return None
        avg = float(np.mean([scores[tf] for tf in ltf]))
        sgn = 1 if avg > 0 else -1
        if abs(avg) < p.mom_min_score or not all(scores[tf] * sgn > 0.1 for tf in ltf):
            return None
        if scores.get("4h", 0) * sgn < -p.mom_max_4h_against:
            return None
        r15 = snap["15m"].get("rsi")
        if r15 is not None and ((sgn > 0 and r15 > p.mom_max_rsi) or (sgn < 0 and r15 < 100 - p.mom_max_rsi)):
            return None
        vol = snap["15m"].get("vol_ratio")
        if vol is not None and vol < p.mom_min_vol:
            return None
        atr1h = snap["1h"].get("atr") or 0
        broken = [L for L in snapshot.get("levels", [])
                  if L.get("kind") != "rond" and 0 < sgn * (price - L["price"]) <= p.mom_break_atr * atr1h]
        swing = snap["1h"].get("swing_high") if sgn > 0 else snap["1h"].get("swing_low")
        swing_break = swing is not None and sgn * (price - swing) > 0
        if not broken and not swing_break:
            return None
        lv = min(broken, key=lambda L: abs(price - L["price"])) if broken else None
        return {"direction": "long" if sgn > 0 else "short", "sgn": sgn, "ltf_score": round(avg, 3),
                "level": lv["name"] if lv else "nieuw 20-uurs " + ("hoog" if sgn > 0 else "laag"),
                "level_price": lv["price"] if lv else None}

    # -------------------------------------------------------- segmenten
    @staticmethod
    def segment_keys(direction: str, mode: str, regime: str, ts_ms: int, forced: bool,
                     visie: str = "neutraal") -> list[str]:
        hour = (ts_ms // 3_600_000) % 24
        session = "azie" if hour < 8 else ("europa" if hour < 16 else "vs")
        return [f"richting:{direction}", f"sessie:{session}", f"regime:{regime}", f"modus:{mode}",
                f"{direction}+{session}", f"verplicht:{'ja' if forced else 'nee'}",
                f"visie:{visie}", f"{visie}-visie+{regime}"]

    def blocked_segment(self, p: StrategyParams, direction: str, mode: str, regime: str, now_ms: int,
                        forced: bool, visie: str = "neutraal") -> str | None:
        blocked = p.blocked_segments or {}
        for k in self.segment_keys(direction, mode, regime, now_ms, forced, visie):
            until = blocked.get(k)
            if until and until > now_ms:
                return k
        return None

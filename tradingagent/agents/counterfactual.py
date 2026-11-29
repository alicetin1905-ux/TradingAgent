"""Tegenfeitelijke test voor de Review Agent: "wat als deze parameter anders was geweest?"

Neemt de opgeslagen snapshots van eerdere signalen, laat de Chart Agent opnieuw beslissen
met de kandidaat-parameters (`decide`) en speelt het resultaat af op de echte 1m-candles
met dezelfde ordersimulatie als de paper broker (limit-fill, eerste winstname, trailing
stop, fees). Resultaat per trade in R (1R = afstand entry-stop).

Zo wordt een aanpassing alleen doorgevoerd als hij op de laatste trades aantoonbaar beter
had gewerkt, in plaats van op basis van één vuistregel.
"""
from __future__ import annotations

import copy
import logging

from ..brokers import PaperBroker
from ..config import RiskConfig
from ..market import MarketData
from ..storage import Storage
from ..strategy_params import StrategyParams
from .chart_agent import ChartAgent

log = logging.getLogger(__name__)


class Counterfactual:
    def __init__(self, chart: ChartAgent, market: MarketData, risk: RiskConfig, horizon_hours: float = 36.0):
        self.chart = chart
        self.market = market
        self.risk = risk
        self.horizon_ms = int(horizon_hours * 3_600_000)
        self._sim = PaperBroker(market, Storage(":memory:"), risk)
        self._candles: dict[int, object] = {}

    def _path(self, ts: int):
        if ts not in self._candles:
            self._candles[ts] = self.market.candles("1m", ts, ts + self.horizon_ms)
        return self._candles[ts]

    def outcome_r(self, signal: dict, params: StrategyParams) -> float | None:
        """R-resultaat van één oud signaal met andere parameters; 0 = geen trade; None = niet te testen."""
        snap = copy.deepcopy(signal.get("snapshot") or {})
        if "price" not in snap or "timeframes" not in snap:
            return None                     # signaal van vóór de snapshot-uitbreiding
        sig = self.chart.decide(snap, signal["ts"], threshold=snap.get("threshold"),
                                relaxed=bool(snap.get("relaxed")), last_call=bool(snap.get("last_call")),
                                params=params, forced=bool(signal.get("forced")))
        if not sig.actionable:
            return 0.0
        candles = self._path(signal["ts"])
        if candles is None or len(candles) == 0:
            return None
        s = 1 if sig.direction == "long" else -1
        t = {"side": sig.direction, "status": "pending", "entry_price": sig.entry, "entry_limit": sig.entry,
             "initial_stop_loss": sig.stop_loss, "stop_loss": sig.stop_loss, "take_profit": sig.take_profit,
             "breakeven_at_r": sig.breakeven_at_r, "breakeven_done": 0, "partial_done": 0, "partial_pnl": 0.0,
             "partial_fraction": sig.partial_fraction, "trail_r": sig.trail_r,
             "amount": 1.0, "remaining_amount": 1.0, "fees": 0.0, "funding": 0.0, "best_price": sig.entry,
             "entry_time": signal["ts"]}
        deadline = signal["ts"] + (sig.entry_timeout_min or self.risk.entry_timeout_minutes) * 60_000
        upd: dict = {}
        exit_info = None
        for c in candles.itertuples():
            end = int(c.ts) + 60_000
            if t["status"] == "pending":
                if c.ts >= deadline:
                    return 0.0              # niet gevuld
                if not (c.low < sig.entry if s > 0 else c.high > sig.entry):
                    continue
                t.update(status="open", entry_time=end,
                         fees=sig.entry * self.risk.maker_fee_pct / 100)
            exit_info = self._sim._step_open(t, c, end, upd)
            if exit_info:
                break
            limit = self.risk.runner_max_hold_hours if t.get("partial_done") else self.risk.max_hold_hours
            if end - t["entry_time"] >= limit * 3_600_000:
                exit_info = {"price": float(c.close), "fee": float(c.close) * t["remaining_amount"] * self.risk.taker_fee_pct / 100}
                break
        if t["status"] != "open":
            return 0.0
        if exit_info is None:               # einde van de beschikbare data: afrekenen op laatste prijs
            last = float(candles["close"].iloc[-1])
            exit_info = {"price": last, "fee": last * t["remaining_amount"] * self.risk.taker_fee_pct / 100}
        gross = s * (exit_info["price"] - sig.entry) * t["remaining_amount"] + (t.get("partial_pnl") or 0)
        pnl = gross - (t["fees"] or 0) - exit_info["fee"] - (t.get("funding") or 0)
        risk = abs(sig.entry - sig.stop_loss)
        return round(pnl / risk, 3) if risk > 0 else None

    def compare(self, signals: list[dict], old: StrategyParams, new: StrategyParams) -> dict:
        old_r, new_r, n = 0.0, 0.0, 0
        for sgnl in signals:
            a, b = self.outcome_r(sgnl, old), self.outcome_r(sgnl, new)
            if a is None or b is None:
                continue
            old_r += a
            new_r += b
            n += 1
        return {"n": n, "oud_r": round(old_r, 2), "nieuw_r": round(new_r, 2), "verschil_r": round(new_r - old_r, 2)}

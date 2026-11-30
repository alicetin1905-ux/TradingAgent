"""Orchestrator: laat de drie agents samenwerken en bewaakt het dagquotum (1-3 trades/dag).

Elke stap (standaard elke 60 s):
  1. Execution Agent bewaakt de open positie (SL/TP/break-even/max houdtijd).
  2. Review Agent analyseert trades waarvan de nakijktijd verstreken is en stuurt bij.
  3. Als er ruimte is (geen positie, quotum niet vol, cooldown voorbij) analyseert de
     Chart Agent alle timeframes; een actiebaar signaal gaat naar de Execution Agent.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from .agents.chart_agent import ChartAgent
from .agents.execution_agent import ExecutionAgent, day_start_ms
from .agents.review_agent import ReviewAgent
from .annotations import Annotator, candle_series
from .config import Config
from .market import MarketData
from .storage import Storage

log = logging.getLogger(__name__)


class Orchestrator:
    def __init__(self, cfg: Config, market: MarketData, storage: Storage,
                 chart: ChartAgent, execution: ExecutionAgent, review: ReviewAgent):
        self.cfg = cfg
        self.market = market
        self.storage = storage
        self.chart = chart
        self.execution = execution
        self.review = review
        self._last_status = None
        self.publish = False      # live: status voor het dashboard wegschrijven
        self.news = None          # NewsService (alleen live; historisch nieuws bestaat niet via RSS)
        self.macro = None         # MacroCalendar (alleen live)
        self._last_sig = None
        self.annotator = Annotator(storage)
        self.trend = None         # TrendStrategy (strategy: trend)

    def quota_state(self, now_ms: int) -> dict:
        s = self.cfg.schedule
        tz = self.execution.tz
        today = day_start_ms(now_ms, tz)
        n = len(self.storage.trades_since(today))
        hour = datetime.fromtimestamp(now_ms / 1000, tz=tz).hour
        last = self.storage.last_entry_time()
        return {
            "trades_today": n,
            "quota_full": n >= s.max_trades_per_day,
            "need_minimum": n < s.min_trades_per_day and hour >= s.force_after_hour,
            "last_call": n < s.min_trades_per_day and hour >= s.last_call_hour,
            "cooldown": last is not None and now_ms - last < s.cooldown_minutes * 60_000,
        }

    def step(self, now_ms: int) -> dict:
        self._last_sig = None
        result = self._step(now_ms)
        if self.publish:
            try:
                self.publish_state(now_ms, self._last_sig)
            except Exception:
                log.exception("Dashboard-status wegschrijven mislukt")
        return result

    def publish_state(self, now_ms: int, sig=None) -> None:
        """Schrijft de actuele toestand van de drie agents weg voor het dashboard."""
        price = self.market.last_price(now_ms)
        frames = self.market.frames(now_ms)
        if sig is None:   # Chart Agent blijft ook analyseren als er een positie open staat
            sig = self.chart.analyze(frames, now_ms, price, futures=self._futures(now_ms),
                                     news=self._news(now_ms), blackout=self._blackout(now_ms),
                                     liquidity=self._liquidity(now_ms, frames, price))
        snap = sig.snapshot
        try:
            self.annotator.observe(now_ms, price, sig)
        except Exception:
            log.exception("aantekeningen bijwerken mislukt")
        self.storage.set_kv("chart_state", {
            "ts": now_ms, "price": price, "direction": sig.direction, "confluence": sig.confluence,
            "agreement": sig.agreement, "confidence": sig.confidence, "reasons": sig.reasons,
            "forced": sig.forced, "entry": sig.entry, "stop_loss": sig.stop_loss, "take_profit": sig.take_profit,
            "threshold": snap.get("threshold"), "timeframes": snap.get("timeframes", {}),
            "weights": self.chart.params.tf_weights, "params_version": self.chart.params.version,
            "min_agreement": self.chart.params.min_agreement, "futures": snap.get("futures"),
            "w_futures": self.chart.params.w_futures, "news": self._news(now_ms), "w_news": self.chart.params.w_news,
            "regime": snap.get("regime"), "levels": snap.get("levels"), "mode": snap.get("mode"),
            "liquidity": snap.get("liquidity"), "liq_adjustments": snap.get("liq_adjustments"),
            "outlook": snap.get("outlook"), "visie": snap.get("visie"),
            "exit_params": {"breakeven_at_r": self.chart.params.breakeven_at_r,
                            "partial_fraction": self.chart.params.partial_fraction,
                            "trail_r": self.chart.params.trail_r},
            "entry_mode": sig.entry_mode, "level_adjustments": snap.get("level_adjustments"),
            "macro": {"blackout": self._blackout(now_ms),
                      "upcoming": self.macro.upcoming(now_ms) if self.macro else []},
            "candles": candle_series(frames, price, now_ms),
            "notes": self.annotator.notes(),
            "blocked_segments": {k: v for k, v in (self.chart.params.blocked_segments or {}).items() if v > now_ms},
            "strategy": self._trend_status(frames, price),
        })
        self.storage.set_kv("execution_state", self.execution.state(now_ms, price))
        self.storage.set_kv("quota_state", self.quota_state(now_ms))
        self.storage.set_kv("heartbeat", now_ms)

    def _trend_status(self, frames: dict, price: float) -> dict:
        if self.trend is None:
            return {"name": "confluence"}
        st = self.trend.status(frames, price)
        st["name"] = "trend"
        st["last"] = self.storage.get_kv("trend_last_signal")
        return st

    def _step_trend(self, now_ms: int, result: dict) -> dict:
        """Trend-strategie: Supertrend-trades bijsturen en nieuwe signalen van beide setups uitvoeren."""
        frames = self.market.frames(now_ms)
        price = self.market.last_price(now_ms)
        for t in self.storage.open_trades():
            act = self.trend.manage(t, frames)
            if not act:
                continue
            if act[0] == "close":
                done = self.execution.close_trade(t, now_ms, act[1])
                if done:
                    result["closed"] = done["id"]
            elif act[0] == "stop":
                self.execution.move_stop(t, act[1])
        q = self.quota_state(now_ms)
        result["quota"] = q
        open_ts = self.storage.open_trades()
        for sig in self.trend.entries(frames, now_ms, price, open_ts):
            self._last_sig = sig
            result.setdefault("signals", []).append({"setup": sig.setup, "direction": sig.direction, "reasons": sig.reasons})
            log.info("Chart Agent (%s): %s | %s", sig.setup, sig.direction, "; ".join(sig.reasons))
            if not sig.actionable:
                self.storage.add_signal(sig.to_dict(), "rejected", "; ".join(sig.reasons))
                continue
            if q["quota_full"]:
                self.storage.add_signal(sig.to_dict(), "rejected", "dagquotum vol")
                continue
            ok, reason, _ = self.execution.evaluate(sig, now_ms)
            sig_id = self.storage.add_signal(sig.to_dict(), "executed" if ok else "rejected", reason)
            self.storage.set_kv("trend_last_signal", {"ts": now_ms, "setup": sig.setup, "direction": sig.direction,
                                                      "action": "executed" if ok else "rejected", "reason": reason,
                                                      "why": sig.reasons[0] if sig.reasons else ""})
            try:
                self.annotator.signal(now_ms, sig, ok, reason)
            except Exception:
                log.exception("aantekening signaal mislukt")
            if ok:
                trade = self.execution.execute(sig, sig_id, now_ms)
                if trade:
                    result.setdefault("opened", []).append(trade["id"])
            else:
                log.info("Signaal geweigerd door Execution Agent: %s", reason)
        return result

    def _liquidity(self, now_ms: int, frames: dict, price: float) -> dict | None:
        if not self.cfg.exchange.use_liquidity:
            return None
        try:
            return self.market.liquidation_map(now_ms, price, frames.get("1h"))
        except Exception as e:
            log.warning("liquidatieclusters niet beschikbaar: %s", e)
            return None

    def _blackout(self, now_ms: int) -> dict | None:
        if self.macro is None:
            return None
        self.macro.refresh(now_ms)
        return self.macro.blackout(now_ms)

    def _news(self, now_ms: int) -> dict | None:
        if self.news is None:
            return None
        try:
            self.news.refresh(now_ms)
            return self.news.sentiment(now_ms)
        except Exception as e:
            log.warning("nieuws niet beschikbaar: %s", e)
            return None

    def _futures(self, now_ms: int) -> dict | None:
        if not self.cfg.exchange.use_futures_data:
            return None
        try:
            return self.market.futures(now_ms)
        except Exception as e:
            log.warning("futures-data niet beschikbaar: %s", e)
            return None

    def _step(self, now_ms: int) -> dict:
        result: dict = {"ts": now_ms}
        closed = self.execution.manage(now_ms)
        if closed:
            result["closed"] = closed["id"]
        for t in self.storage.due_reviews(now_ms):
            result.setdefault("reviews", []).append(self.review.review(t, now_ms))
        if self.trend is not None:
            return self._step_trend(now_ms, result)

        if self.storage.open_trade():
            return result
        q = self.quota_state(now_ms)
        result["quota"] = q
        if q["quota_full"] or q["cooldown"]:
            return result

        forced = q["need_minimum"]
        frames = self.market.frames(now_ms)
        price = self.market.last_price(now_ms)
        p = self.chart.params
        sig = self.chart.analyze(frames, now_ms, price,
                                 threshold=p.fallback_threshold if forced else None, relaxed=forced,
                                 last_call=q["last_call"], futures=self._futures(now_ms), news=self._news(now_ms),
                                 blackout=self._blackout(now_ms), forced=forced,
                                 liquidity=self._liquidity(now_ms, frames, price))
        sig.forced = forced
        self._last_sig = sig
        result["signal"] = {"direction": sig.direction, "confluence": sig.confluence,
                            "reasons": sig.reasons, "forced": forced}
        status = (sig.direction, tuple(sig.reasons[:1]))
        if status != self._last_status:
            log.info("Chart Agent: %s | %s", sig.direction, "; ".join(sig.reasons))
            self._last_status = status
        if not sig.actionable:
            return result

        ok, reason, _ = self.execution.evaluate(sig, now_ms, 0.5 if forced else 1.0)
        sig_id = self.storage.add_signal(sig.to_dict(), "executed" if ok else "rejected", reason)
        try:
            self.annotator.signal(now_ms, sig, ok, reason)
        except Exception:
            log.exception("aantekening signaal mislukt")
        if ok:
            # last call: market-order zodat het dagminimum niet strandt op een ongevulde limit-order
            trade = self.execution.execute(sig, sig_id, now_ms, risk_factor=0.5 if forced else 1.0,
                                           force_market=q["last_call"])
            result["opened"] = trade["id"] if trade else None
        else:
            log.info("Signaal geweigerd door Execution Agent: %s", reason)
        return result

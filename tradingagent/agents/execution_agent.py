"""Agent 2 - Execution Agent.

Voert de echte trades uit met zijn EIGEN parameters (RiskConfig): risico per trade,
leverage, dagverlieslimiet, drawdown kill switch, R:R-minimum, positiegrootte.
De Execution Agent heeft het laatste woord: hij kan elk signaal van de Chart Agent
weigeren, ook een "verplicht" dagminimum-signaal.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from ..brokers import Broker, partial_level
from ..config import RiskConfig
from ..storage import Storage
from .chart_agent import Signal

log = logging.getLogger(__name__)


def day_start_ms(now_ms: int, tz=timezone.utc) -> int:
    """Middernacht van vandaag in tijdzone `tz`."""
    d = datetime.fromtimestamp(now_ms / 1000, tz=tz)
    return int(datetime(d.year, d.month, d.day, tzinfo=tz).timestamp() * 1000)


def week_start_ms(now_ms: int, tz=timezone.utc) -> int:
    """Maandag 00:00 van de huidige week in tijdzone `tz`."""
    d = datetime.fromtimestamp(now_ms / 1000, tz=tz)
    monday = d.date().toordinal() - d.weekday()
    m = datetime.fromordinal(monday)
    return int(datetime(m.year, m.month, m.day, tzinfo=tz).timestamp() * 1000)


def next_funding_ms(now_ms: int, interval_h: float = 8.0) -> int:
    step = int(interval_h * 3_600_000)
    return (now_ms // step + 1) * step


class ExecutionAgent:
    max_positions = 1
    asset = "BTC"            # basismunt, alleen voor meldingen (factory zet dit)

    def __init__(self, risk: RiskConfig, broker: Broker, storage: Storage, mode: str, review_delay_ms: int,
                 tz=timezone.utc):
        self.risk = risk
        self.tz = tz            # tijdzone van de handelsdag en -week
        self.broker = broker
        self.storage = storage
        self.mode = mode
        self.review_delay_ms = review_delay_ms

    # ------------------------------------------------------ eigen kapitaal
    def equity(self) -> float:
        """Toegewezen kapitaal + eigen gerealiseerde PnL (nooit meer dan de echte balans)."""
        eq = self.risk.capital_usd + self.storage.realized_pnl_since(0)
        if self.mode != "paper":
            eq = min(eq, self.broker.balance())
        return eq

    def base_risk_pct(self) -> float:
        """Basisrisico in % van equity: risk_per_trade_usd t.o.v. het startkapitaal."""
        r = self.risk
        if r.risk_per_trade_usd > 0:
            return r.risk_per_trade_usd / r.capital_usd * 100
        return r.risk_per_trade_pct

    def risk_pct(self, equity: float, peak: float) -> tuple[float, str]:
        """De agent bepaalt zelf zijn risico: vol risico als het goed gaat, minder na een
        verliesreeks of in drawdown. Nooit meer dan het basisrisico."""
        r = self.risk
        base = self.base_risk_pct()
        if not r.adaptive_risk:
            return base, "vast risico"
        streak = 0
        for t in reversed(self.storage.closed_trades()[-5:]):
            if t["pnl"] >= 0:
                break
            streak += 1
        dd = (peak - equity) / peak * 100 if peak > 0 else 0.0
        factor = max(0.5, 1 - 0.2 * streak) * max(0.5, 1 - 0.5 * dd / r.max_drawdown_pct)
        pct = max(min(r.min_risk_per_trade_pct, base), base * factor)
        return round(pct, 3), f"verliesreeks {streak}, drawdown {dd:.1f}%"

    # --------------------------------------------------------- risk gate
    def _stored_peak(self) -> float | None:
        """Opgeslagen piek-equity; vervalt als capital_usd in de config veranderd is."""
        peak = self.storage.get_kv("peak_equity")
        cap = self.storage.get_kv("peak_capital")
        if peak is None or (cap is not None and float(cap) != self.risk.capital_usd):
            return None
        return float(peak)

    def _update_peak(self, balance: float) -> float:
        peak = max(self._stored_peak() or balance, balance)
        self.storage.set_kv("peak_equity", peak)
        self.storage.set_kv("peak_capital", self.risk.capital_usd)
        return peak

    def evaluate(self, sig: Signal, now_ms: int, risk_factor: float = 1.0) -> tuple[bool, str, float]:
        """Controleert een signaal tegen alle risicoregels. Retourneert (ok, reden, hoeveelheid BTC)."""
        r = self.risk
        if not sig.actionable:
            return False, "geen actiebaar signaal", 0.0
        open_ts = self.storage.open_trades()
        if len(open_ts) >= self.max_positions:
            return False, "er staat al een positie open" if self.max_positions == 1 else \
                f"maximaal {self.max_positions} posities tegelijk", 0.0
        setup = getattr(sig, "setup", None)
        if setup and any(t.get("setup") == setup for t in open_ts):
            return False, f"er loopt al een {setup}-trade", 0.0
        if any(t["side"] != sig.direction for t in open_ts):
            return False, "tegengestelde positie staat open", 0.0
        if self.storage.get_kv("halted"):
            return False, "KILL SWITCH actief (max drawdown bereikt) - handmatig resetten", 0.0

        balance = self.equity()
        peak = self._update_peak(balance)
        if balance <= peak * (1 - r.max_drawdown_pct / 100):
            self.storage.set_kv("halted", True)
            log.error("Max drawdown bereikt: balans %.2f vs piek %.2f. Handel gestopt.", balance, peak)
            return False, "max drawdown bereikt - kill switch geactiveerd", 0.0

        today = day_start_ms(now_ms, self.tz)
        day_pnl = self.storage.realized_pnl_since(today)
        day_start_balance = balance - day_pnl
        day_limit = r.max_daily_loss_usd if r.max_daily_loss_usd > 0 else day_start_balance * r.max_daily_loss_pct / 100
        day_budget = day_limit + day_pnl          # wat er vandaag nog verloren mag worden
        if day_budget <= 0:
            return False, f"dagverlieslimiet bereikt ({day_pnl:.2f} van -{day_limit:.2f})", 0.0
        week_pnl = self.storage.realized_pnl_since(week_start_ms(now_ms, self.tz))
        week_budget = r.max_weekly_loss_usd + week_pnl if r.max_weekly_loss_usd > 0 else float("inf")
        if week_budget <= 0:
            return False, f"weekverlieslimiet bereikt ({week_pnl:.2f} van -{r.max_weekly_loss_usd:.2f})", 0.0
        sgn = 1 if sig.direction == "long" else -1
        fr = self.broker.funding_rate(now_ms)
        mins = (next_funding_ms(now_ms, r.funding_interval_hours) - now_ms) / 60_000
        if r.expensive_funding_pct > 0 and fr is not None and fr * sgn > r.expensive_funding_pct / 100 \
                and mins <= r.funding_avoid_minutes:
            return False, f"dure funding ({fr * 100:.3f}%) over {mins:.0f} min tegen deze richting", 0.0

        entry, sl, tp = sig.entry, sig.stop_loss, sig.take_profit
        long = sig.direction == "long"
        if (long and not (sl < entry < tp)) or (not long and not (tp < entry < sl)):
            return False, "SL/TP aan de verkeerde kant van de entry", 0.0
        sl_pct = abs(entry - sl) / entry * 100
        if sl_pct > r.max_sl_distance_pct:
            return False, f"stop te ver weg ({sl_pct:.2f}%)", 0.0
        if sl_pct < r.min_sl_distance_pct:
            return False, f"stop te dichtbij ({sl_pct:.2f}%)", 0.0
        entry_fee = r.maker_fee_pct if r.order_type == "limit" else r.taker_fee_pct
        fee_cost = entry * (entry_fee + r.taker_fee_pct) / 100      # pad naar de stop: entry + market-exit
        tp_fee = entry * (entry_fee + r.maker_fee_pct) / 100        # pad naar het doel: entry + limit-exit
        rr = (abs(tp - entry) - tp_fee) / (abs(entry - sl) + fee_cost)
        if rr < r.min_reward_risk:
            return False, f"reward/risk na fees {rr:.2f} < {r.min_reward_risk}", 0.0

        pct, why = self.risk_pct(balance, peak)
        quality = 1.0
        if r.quality_sizing:   # sterk signaal = vol risico, randgeval = minder
            q = max(0.0, min(1.0, ((sig.confidence or 0) - 0.25) / 0.35))
            quality = r.min_quality_factor + (1 - r.min_quality_factor) * q
            why += f", signaalkwaliteit x{quality:.2f}"
        visie = (sig.snapshot or {}).get("visie")
        if visie == "tegen" and r.outlook_against_factor < 1:
            quality *= r.outlook_against_factor
            why += f", tegen je visie x{r.outlook_against_factor:.2f}"
        risk_amount = balance * pct / 100 * risk_factor * quality
        budget = min(day_budget, week_budget)
        if risk_amount > budget:                  # nooit voorbij de dag- of weeklimiet riskeren
            risk_amount = budget
            why += f", beperkt door {'dag' if day_budget <= week_budget else 'week'}budget {budget:.2f}"
        loss_per_btc = abs(entry - sl) + fee_cost
        amount = risk_amount / loss_per_btc
        max_amount = balance * r.max_leverage / entry
        amount = self.broker.round_amount(min(amount, max_amount))
        if amount <= 0 or amount < self.broker.min_amount:
            return False, f"positie te klein ({amount} {self.asset}) voor deze balans/stop", 0.0
        return True, (f"ok: {amount} {self.asset}, risico {risk_amount:.2f} ({pct * risk_factor * quality:.2f}% van "
                      f"{balance:.2f}; {why}), R:R {rr:.2f}"), amount

    # ------------------------------------------------------------- status
    def state(self, now_ms: int, price: float | None = None) -> dict:
        """Momentopname voor het dashboard."""
        r = self.risk
        eq = self.equity()
        peak = max(self._stored_peak() or eq, eq)
        pct, why = self.risk_pct(eq, peak)
        day_pnl = self.storage.realized_pnl_since(day_start_ms(now_ms, self.tz))
        day_limit = r.max_daily_loss_usd if r.max_daily_loss_usd > 0 else (eq - day_pnl) * r.max_daily_loss_pct / 100
        positions = [self._position_view(t, price) for t in self.storage.open_trades()]
        return {
            "ts": now_ms, "mode": self.mode, "price": price, "capital": r.capital_usd,
            "equity": round(eq, 2), "peak": round(peak, 2),
            "drawdown_pct": round((peak - eq) / peak * 100, 2) if peak else 0.0,
            "max_drawdown_pct": r.max_drawdown_pct, "risk_pct": pct,
            "risk_usd": round(eq * pct / 100, 2), "risk_reason": why,
            "day_pnl": round(day_pnl, 2), "day_limit": round(day_limit, 2),
            "week_pnl": round(self.storage.realized_pnl_since(week_start_ms(now_ms, self.tz)), 2),
            "week_limit": r.max_weekly_loss_usd, "funding_rate": self.broker.funding_rate(now_ms),
            "next_funding": next_funding_ms(now_ms, r.funding_interval_hours),
            "max_leverage": r.max_leverage, "halted": bool(self.storage.get_kv("halted")),
            "position": positions[-1] if positions else None, "positions": positions,
            "max_positions": self.max_positions,
        }

    def _position_view(self, open_t: dict, price: float | None) -> dict:
        r = self.risk
        sgn = 1 if open_t["side"] == "long" else -1
        remaining = open_t.get("remaining_amount") or open_t["amount"]
        if open_t["status"] == "pending":
            upnl = 0.0
        else:
            upnl = sgn * ((price or open_t["entry_price"]) - open_t["entry_price"]) * remaining \
                + (open_t.get("partial_pnl") or 0) - (open_t["fees"] or 0) - (open_t.get("funding") or 0)
        pos = {k: open_t.get(k) for k in ("id", "side", "status", "entry_time", "entry_price", "amount",
                                          "stop_loss", "initial_stop_loss", "take_profit", "breakeven_done",
                                          "risk_amount", "entry_deadline", "partial_done", "partial_price",
                                          "partial_pnl", "best_price", "order_type", "entry_mode", "funding",
                                          "setup", "max_hold_hours")}
        pos.update(remaining_amount=remaining, partial_level=partial_level(open_t, r),
                   unrealized_pnl=round(upnl, 2),
                   unrealized_r=round(upnl / open_t["risk_amount"], 2) if open_t["risk_amount"] else 0.0)
        return pos

    # ----------------------------------------------------------- execute
    def execute(self, sig: Signal, signal_id: int, now_ms: int, risk_factor: float = 1.0,
                force_market: bool = False) -> dict | None:
        ok, reason, amount = self.evaluate(sig, now_ms, risk_factor)
        if not ok:
            log.info("Execution Agent weigert signaal: %s", reason)
            return None
        stub = {"side": sig.direction, "entry_price": sig.entry, "initial_stop_loss": sig.stop_loss,
                "stop_loss": sig.stop_loss, "take_profit": sig.take_profit, "breakeven_at_r": sig.breakeven_at_r,
                "partial_fraction": sig.partial_fraction, "trail_r": sig.trail_r}
        order_type = "market" if force_market or getattr(sig, "force_market", False) else self.risk.order_type
        timeout = sig.entry_timeout_min or self.risk.entry_timeout_minutes
        res = self.broker.place_entry(sig.direction, amount, sig.entry, sig.stop_loss, sig.take_profit, stub, now_ms,
                                      order_type=order_type, timeout_min=timeout)
        sl, tp = sig.stop_loss, sig.take_profit
        if res["status"] == "open":
            price = res["price"]
            if self.mode == "paper":   # paper market-order: stop/doel op de fill-prijs verankeren
                shift = price - sig.entry
                sl, tp = sl + shift, tp + shift
        else:
            price = res["limit"]
        trade = {
            "signal_id": signal_id, "mode": self.mode, "side": sig.direction, "status": res["status"],
            "order_type": order_type, "created_time": now_ms, "entry_mode": sig.entry_mode, "funding": 0.0,
            "partial_fraction": sig.partial_fraction, "trail_r": sig.trail_r,
            "setup": getattr(sig, "setup", None), "max_hold_hours": getattr(sig, "max_hold_hours", None),
            "entry_time": res.get("time", now_ms), "entry_price": price, "amount": res["amount"],
            "remaining_amount": res["amount"], "entry_limit": res.get("limit"), "entry_deadline": res.get("deadline"),
            "stop_loss": sl, "initial_stop_loss": sl, "take_profit": tp,
            "breakeven_at_r": sig.breakeven_at_r, "breakeven_done": 0, "partial_done": 0, "partial_pnl": 0.0,
            "best_price": price, "risk_amount": abs(price - sl) * res["amount"],
            "fees": res["fee"], "order_ids": res["order_ids"],
        }
        trade["id"] = self.storage.add_trade(trade)
        if res["status"] == "pending":
            log.info("LIMIT-ORDER #%s %s %.4f %s @ %.2f (%s, geldig %d min) SL %.2f TP %.2f (%s)",
                     trade["id"], sig.direction.upper(), res["amount"], self.asset, price, sig.entry_mode, timeout,
                     sl, tp, reason)
        else:
            log.info("TRADE GEOPEND #%s %s %.4f %s @ %.2f SL %.2f TP %.2f (%s)",
                     trade["id"], sig.direction.upper(), res["amount"], self.asset, price, sl, tp, reason)
        return trade

    # ------------------------------------------------------------ manage
    def manage(self, now_ms: int) -> dict | None:
        """Bewaakt alle open posities / limit-orders. Retourneert de (laatst) net gesloten trade."""
        closed = None
        for trade in self.storage.open_trades():
            closed = self._manage_one(trade, now_ms) or closed
        return closed

    def _manage_one(self, trade: dict, now_ms: int) -> dict | None:
        was_pending = trade["status"] == "pending"
        upd = self.broker.poll(trade, now_ms)
        exit_info = upd.pop("exit", None)
        if upd:
            if upd.get("status") == "open" and "risk_amount" not in upd:
                ep = upd.get("entry_price", trade["entry_price"])
                upd["risk_amount"] = abs(ep - trade["initial_stop_loss"]) * upd.get("amount", trade["amount"])
            self.storage.update_trade(trade["id"], **upd)
            trade.update(upd)
        if trade["status"] == "cancelled":
            if self._reprice(trade, now_ms):
                return None
            log.info("Limit-order #%s niet gevuld - geannuleerd", trade["id"])
            return None
        if was_pending and trade["status"] == "open":
            log.info("LIMIT-ORDER GEVULD #%s %s %.4f %s @ %.2f", trade["id"], trade["side"].upper(),
                     trade["amount"], self.asset, trade["entry_price"])
        if upd.get("partial_done") and not exit_info:
            log.info("Eerste winstname #%s @ %.2f (+%.2f), stop naar break-even", trade["id"],
                     trade["partial_price"], trade["partial_pnl"])
        if exit_info is None and trade["status"] == "open":
            limit = self.risk.runner_max_hold_hours if trade.get("partial_done") else self.risk.max_hold_hours
            if trade.get("setup"):     # trend-trades: eigen houdtijd (Supertrend: geen limiet)
                limit = trade.get("max_hold_hours") or float("inf")
            if now_ms - trade["entry_time"] >= limit * 3_600_000:
                exit_info = self.broker.close(trade, now_ms, "max_hold_time")
            elif self._expensive_funding_ahead(trade, now_ms):
                exit_info = self.broker.close(trade, now_ms, "dure_funding")
        if exit_info is None:
            return None
        return self._finalize(trade, exit_info)

    def close_trade(self, trade: dict, now_ms: int, reason: str) -> dict | None:
        """Sluit een open positie op de markt (bv. Supertrend-omslag)."""
        if trade["status"] != "open":
            return None
        return self._finalize(trade, self.broker.close(trade, now_ms, reason))

    def move_stop(self, trade: dict, new_sl: float) -> None:
        """Verplaatst de stop (alleen in de richting van de trade)."""
        s = 1 if trade["side"] == "long" else -1
        if trade["status"] != "open" or s * (new_sl - trade["stop_loss"]) <= 0:
            return
        upd = self.broker.move_stop(trade, new_sl) or {}
        upd["stop_loss"] = new_sl
        self.storage.update_trade(trade["id"], **upd)
        log.info("Stop #%s (%s) verplaatst naar %.2f", trade["id"], trade.get("setup") or "", new_sl)

    def _reprice(self, trade: dict, now_ms: int) -> bool:
        """Directe limit-entry niet gevuld: één keer opnieuw plaatsen op de actuele prijs, als die nog
        dicht bij de oorspronkelijke entry ligt. Terugval-entries verlopen gewoon."""
        ids = trade.get("order_ids") or {}
        if trade.get("entry_mode") == "pullback" or ids.get("reprices", 0) >= self.risk.limit_reprices:
            return False
        res = self.broker.reprice(trade, now_ms, self.risk.entry_timeout_minutes)
        if not res:
            return False
        shift = res["limit"] - trade["entry_limit"]
        if abs(shift) > 0.5 * abs(trade["entry_limit"] - trade["initial_stop_loss"]):
            self.broker.cancel_entry({**trade, "order_ids": res["order_ids"]})
            return False
        values = dict(status="pending", entry_limit=res["limit"], entry_price=res["limit"],
                      entry_deadline=res["deadline"], entry_time=now_ms,
                      stop_loss=trade["stop_loss"] + shift, initial_stop_loss=trade["initial_stop_loss"] + shift,
                      take_profit=trade["take_profit"] + shift, best_price=res["limit"],
                      order_ids={**res["order_ids"], "reprices": ids.get("reprices", 0) + 1})
        self.storage.update_trade(trade["id"], **values)
        log.info("Limit-order #%s niet gevuld - opnieuw geplaatst op %.2f (verschoven %.2f)", trade["id"],
                 res["limit"], shift)
        return True

    def _expensive_funding_ahead(self, trade: dict, now_ms: int) -> bool:
        """Positie die nog niet in de plus staat sluiten vlak voor een dure funding-betaling."""
        r = self.risk
        if trade.get("partial_done") or r.expensive_funding_pct <= 0:
            return False
        mins = (next_funding_ms(now_ms, r.funding_interval_hours) - now_ms) / 60_000
        if mins > 10:
            return False
        fr = self.broker.funding_rate(now_ms)
        sgn = 1 if trade["side"] == "long" else -1
        if fr is None or fr * sgn <= r.expensive_funding_pct / 100:
            return False
        price = self.broker.last_price(now_ms)
        upnl_r = sgn * (price - trade["entry_price"]) / abs(trade["entry_price"] - trade["initial_stop_loss"])
        return upnl_r < 0.3

    # --------------------------------------------------------- herstart
    def reconcile(self, now_ms: int) -> list[str]:
        """Na een herstart: vergelijkt de database met wat er echt bij de exchange openstaat."""
        trade = self.storage.open_trade()
        res = self.broker.reconcile(trade, now_ms)
        notes = list(res.get("notes", []))
        if res.get("order_ids") and trade:
            self.storage.update_trade(trade["id"], order_ids=res["order_ids"])
        if res.get("adopt"):
            a = res["adopt"]
            t = {"mode": self.mode, "side": a["side"], "status": "open", "order_type": "onbekend",
                 "created_time": now_ms, "entry_time": now_ms, "entry_price": a["entry_price"],
                 "amount": a["amount"], "remaining_amount": a["amount"], "stop_loss": a["stop_loss"],
                 "initial_stop_loss": a["stop_loss"], "take_profit": a["take_profit"], "breakeven_at_r": None,
                 "breakeven_done": 0, "partial_done": 0, "partial_pnl": 0.0, "best_price": a["entry_price"],
                 "risk_amount": abs(a["entry_price"] - a["stop_loss"]) * a["amount"], "fees": 0.0,
                 "funding": 0.0, "entry_mode": "geadopteerd", "order_ids": a["order_ids"]}
            t["id"] = self.storage.add_trade(t)
            notes.append(f"onbekende positie geadopteerd als trade #{t['id']} met noodstop {a['stop_loss']:.2f}")
        for n in notes:
            log.warning("Reconciliatie: %s", n)
        return notes

    def _finalize(self, trade: dict, ex: dict) -> dict:
        sgn = 1 if trade["side"] == "long" else -1
        remaining = trade.get("remaining_amount") or trade["amount"]
        gross = sgn * (ex["price"] - trade["entry_price"]) * remaining + (trade.get("partial_pnl") or 0)
        fees = (trade["fees"] or 0) + ex["fee"]
        funding = ex["funding"] if ex.get("funding") is not None else (trade.get("funding") or 0)
        pnl = gross - fees - funding
        pnl_r = pnl / trade["risk_amount"] if trade["risk_amount"] else 0.0
        self.broker.apply_pnl(pnl)
        values = dict(status="closed", exit_time=ex["time"], exit_price=ex["price"], exit_reason=ex["reason"],
                      pnl=round(pnl, 4), pnl_r=round(pnl_r, 3), fees=round(fees, 4), funding=round(funding, 4),
                      review_due=ex["time"] + self.review_delay_ms)
        self.storage.update_trade(trade["id"], **values)
        trade.update(values)
        self._update_peak(self.equity())
        log.info("TRADE GESLOTEN #%s %s: %s @ %.2f  PnL %.2f (%.2fR)%s",
                 trade["id"], trade["side"], ex["reason"], ex["price"], pnl, pnl_r,
                 " (incl. eerste winstname)" if trade.get("partial_done") else "")
        return trade

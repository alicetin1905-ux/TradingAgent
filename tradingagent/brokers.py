"""Brokers: PaperBroker (simulatie op echte koersen) en CcxtBroker (testnet/live).

Hoeveelheden zijn altijd in BTC. De CcxtBroker rekent intern om naar contracten.

Levenscyclus van een trade:
  pending  -> post-only limit-order staat (maker). Niet gevuld voor de deadline -> cancelled.
  open     -> SL (market, taker), eerste winstname (limit, maker) en TP (limit, maker) staan.
              Bij de eerste winstname: deel eruit, SL naar break-even, daarna meeschuivende stop.
  closed   -> volledig gesloten (stop, break-even, trailing stop, take-profit of houdtijd).
"""
from __future__ import annotations

import logging
import time
from typing import Any

import ccxt

from .config import RiskConfig
from .market import MarketData
from .storage import Storage

log = logging.getLogger(__name__)


# ---------------------------------------------------------------- helpers
def sgn_of(trade: dict) -> int:
    return 1 if trade["side"] == "long" else -1


def r_unit(trade: dict) -> float:
    return abs(trade["entry_price"] - trade["initial_stop_loss"])


def breakeven_price(trade: dict, fee_pct: float) -> float:
    """Break-even inclusief round-trip fees (conservatief met taker-tarief)."""
    return trade["entry_price"] * (1 + sgn_of(trade) * 2 * fee_pct / 100)


def breakeven_trigger(trade: dict) -> float | None:
    if not trade.get("breakeven_at_r"):
        return None
    return trade["entry_price"] + sgn_of(trade) * trade["breakeven_at_r"] * r_unit(trade)


def partial_fraction(trade: dict, risk: RiskConfig) -> float:
    """Deel van de positie bij de eerste winstname. risk.partial_tp_fraction = 0 zet het overal uit;
    anders geldt de waarde die de Chart Agent bij de trade meegaf (leerbaar)."""
    if risk.partial_tp_fraction <= 0:
        return 0.0
    f = trade.get("partial_fraction")
    return float(f) if f else risk.partial_tp_fraction


def trail_distance_r(trade: dict, risk: RiskConfig) -> float:
    return float(trade.get("trail_r") or risk.trail_r)


def partial_level(trade: dict, risk: RiskConfig) -> float | None:
    """Prijs van de eerste winstname, of None als die uit staat / niet tussen entry en TP ligt."""
    if partial_fraction(trade, risk) <= 0:
        return None
    lvl = breakeven_trigger(trade)
    if lvl is None:
        return None
    s = sgn_of(trade)
    if s * (lvl - trade["entry_price"]) <= 0 or s * (trade["take_profit"] - lvl) <= 0:
        return None
    return lvl


class Broker:
    min_amount: float = 0.0001

    def balance(self) -> float: ...
    def round_amount(self, amount: float) -> float: ...
    def place_entry(self, side: str, amount: float, entry: float, sl: float, tp: float,
                    trade_stub: dict, now_ms: int, order_type: str | None = None,
                    timeout_min: int | None = None) -> dict: ...
    def poll(self, trade: dict, now_ms: int) -> dict: ...
    def close(self, trade: dict, now_ms: int, reason: str) -> dict: ...
    def apply_pnl(self, pnl: float) -> None: ...
    def funding_rate(self, now_ms: int) -> float | None: ...
    def last_price(self, now_ms: int) -> float: ...
    def reprice(self, trade: dict, now_ms: int, timeout_min: int) -> dict | None: ...
    def cancel_entry(self, trade: dict) -> None: ...
    def reconcile(self, trade: dict | None, now_ms: int) -> dict: ...
    def move_stop(self, trade: dict, new_sl: float) -> dict: ...


# ======================================================================= paper
class PaperBroker(Broker):
    """Simuleert orders candle-voor-candle op 1m data.

    Conservatieve aannames:
      * een limit-order vult alleen als de prijs er DOORHEEN gaat (niet bij aanraken);
      * raakt een candle zowel de stop als een winstdoel, dan telt de stop;
      * stop-wijzigingen (break-even, trailing) gelden pas vanaf de volgende candle.
    """

    def __init__(self, market: MarketData, storage: Storage, risk: RiskConfig):
        self.market = market
        self.storage = storage
        self.risk = risk
        if storage.get_kv("paper_balance") is None:
            storage.set_kv("paper_balance", risk.capital_usd)

    def balance(self) -> float:
        return float(self.storage.get_kv("paper_balance"))

    def apply_pnl(self, pnl: float) -> None:
        self.storage.set_kv("paper_balance", self.balance() + pnl)

    def round_amount(self, amount: float) -> float:
        return float(int(amount * 10_000) / 10_000)   # 0.0001 BTC stappen (zoals OKX)

    def _taker_fill(self, price: float, side: str, opening: bool) -> float:
        buy = (side == "long") == opening
        slip = self.risk.slippage_pct / 100
        return price * (1 + slip) if buy else price * (1 - slip)

    def _fee(self, price: float, amount: float, maker: bool) -> float:
        return price * amount * (self.risk.maker_fee_pct if maker else self.risk.taker_fee_pct) / 100

    # --------------------------------------------------------------- entry
    def place_entry(self, side, amount, entry, sl, tp, trade_stub, now_ms, order_type=None, timeout_min=None):
        if (order_type or self.risk.order_type) == "market":
            price = self._taker_fill(self.market.last_price(now_ms), side, opening=True)
            return {"status": "open", "price": price, "amount": amount, "fee": self._fee(price, amount, False),
                    "time": now_ms, "order_ids": {"checked_until": now_ms}}
        return {"status": "pending", "limit": entry, "amount": amount, "fee": 0.0,
                "deadline": now_ms + (timeout_min or self.risk.entry_timeout_minutes) * 60_000,
                "order_ids": {"checked_until": now_ms}}

    def funding_rate(self, now_ms):
        return self.market.funding_rate_at(now_ms)

    def last_price(self, now_ms):
        return self.market.last_price(now_ms)

    def reprice(self, trade, now_ms, timeout_min):
        return {"limit": self.market.last_price(now_ms), "deadline": now_ms + timeout_min * 60_000,
                "order_ids": {**trade["order_ids"], "checked_until": now_ms}}

    def cancel_entry(self, trade):
        pass

    def reconcile(self, trade, now_ms):
        return {}   # paper: de 1m-replay in poll() haalt gemiste tijd vanzelf in

    def move_stop(self, trade, new_sl):
        return {}   # paper: poll() leest de stop uit de database

    # ---------------------------------------------------------------- poll
    def poll(self, trade, now_ms):
        since = trade["order_ids"].get("checked_until", trade["entry_time"])
        candles = self.market.candles("1m", since - since % 60_000, now_ms)
        candles = candles[candles["ts"] + 60_000 > since]
        t = dict(trade)
        upd: dict[str, Any] = {}
        checked = since
        for c in candles.itertuples():
            end = int(c.ts) + 60_000
            if t["status"] == "pending":
                if c.ts >= t["entry_deadline"]:
                    upd["status"] = "cancelled"
                    break
                filled = c.low < t["entry_limit"] if t["side"] == "long" else c.high > t["entry_limit"]
                if not filled:
                    checked = end
                    continue
                fee = self._fee(t["entry_limit"], t["amount"], maker=True)
                t.update(status="open", entry_price=t["entry_limit"], entry_time=end, fees=(t["fees"] or 0) + fee,
                         remaining_amount=t["amount"], best_price=t["entry_limit"])
                upd.update({k: t[k] for k in ("status", "entry_price", "entry_time", "fees",
                                             "remaining_amount", "best_price")})
                # dezelfde candle kan ook de stop raken -> hieronder controleren
            exit_info = self._step_open(t, c, end, upd)
            checked = end
            if exit_info:
                upd["exit"] = exit_info
                break
        upd["order_ids"] = {**trade["order_ids"], "checked_until": max(checked, since)}
        return upd

    def _step_open(self, t: dict, c, end: int, upd: dict) -> dict | None:
        """Verwerkt één candle voor een open positie. Muteert t en upd."""
        s = sgn_of(t)
        long = s > 0
        sl, tp = t["stop_loss"], t["take_profit"]
        remaining = t["remaining_amount"] or t["amount"]
        # 1. stop eerst (conservatief)
        if (c.low <= sl) if long else (c.high >= sl):
            px = min(sl, c.open) if long else max(sl, c.open)
            px = self._taker_fill(px, t["side"], opening=False)
            be = breakeven_price(t, self.risk.taker_fee_pct)
            reason = "trailing_stop" if t.get("partial_done") and s * (sl - be) > 1e-9 else (
                "breakeven" if t.get("breakeven_done") else "stop_loss")
            return {"price": px, "time": end, "reason": reason, "fee": self._fee(px, remaining, False)}
        # 2. eerste winstname
        lvl = partial_level(t, self.risk)
        if lvl is not None and not t.get("partial_done") and ((c.high > lvl) if long else (c.low < lvl)):
            part = self.round_amount(t["amount"] * partial_fraction(t, self.risk))
            if 0 < part < remaining:
                gross = s * (lvl - t["entry_price"]) * part
                t["partial_done"], t["partial_price"] = 1, lvl
                t["partial_pnl"] = (t.get("partial_pnl") or 0) + gross
                t["fees"] = (t["fees"] or 0) + self._fee(lvl, part, maker=True)
                t["remaining_amount"] = remaining = round(remaining - part, 8)
                upd.update(partial_done=1, partial_price=lvl, partial_pnl=t["partial_pnl"],
                           fees=t["fees"], remaining_amount=remaining)
                new_sl = breakeven_price(t, self.risk.taker_fee_pct)
                if s * (new_sl - t["stop_loss"]) > 0:
                    t["stop_loss"], t["breakeven_done"] = new_sl, 1
                    upd.update(stop_loss=new_sl, breakeven_done=1)
        # 3. take-profit (limit -> moet erdoorheen)
        if (c.high > tp) if long else (c.low < tp):
            return {"price": tp, "time": end, "reason": "take_profit", "fee": self._fee(tp, remaining, True)}
        # 4. break-even zonder gedeeltelijke winstname
        trig = breakeven_trigger(t)
        if lvl is None and not t.get("breakeven_done") and trig is not None and \
                ((c.high >= trig) if long else (c.low <= trig)):
            t["stop_loss"], t["breakeven_done"] = breakeven_price(t, self.risk.taker_fee_pct), 1
            upd.update(stop_loss=t["stop_loss"], breakeven_done=1)
        # 5. funding-betaling (elke 8 uur): long betaalt bij positieve funding, short ontvangt
        step = int(self.risk.funding_interval_hours * 3_600_000)
        if end % step == 0:
            rate = self.market.funding_rate_at(end)
            if rate:
                cost = s * rate * remaining * c.close
                t["funding"] = upd["funding"] = round((t.get("funding") or 0) + cost, 6)
        # 6. meeschuivende stop na de eerste winstname
        best = t.get("best_price") or t["entry_price"]
        best = max(best, c.high) if long else min(best, c.low)
        t["best_price"] = upd["best_price"] = best
        if t.get("partial_done"):
            trail = best - s * trail_distance_r(t, self.risk) * r_unit(t)
            if s * (trail - t["stop_loss"]) > 0:
                t["stop_loss"] = upd["stop_loss"] = trail
        return None

    def close(self, trade, now_ms, reason):
        px = self._taker_fill(self.market.last_price(now_ms), trade["side"], opening=False)
        remaining = trade.get("remaining_amount") or trade["amount"]
        return {"price": px, "time": now_ms, "reason": reason, "fee": self._fee(px, remaining, False)}


# ======================================================================== ccxt
class CcxtBroker(Broker):
    """Echte orders via ccxt (testnet of live). Verwacht one-way (net) positie-modus.

    Veiligheid: lukt het plaatsen van de stop-loss niet, dan wordt de positie
    onmiddellijk weer gesloten. Een positie zonder stop bestaat nooit bewust.
    """

    def __init__(self, exchange: ccxt.Exchange, symbol: str, risk: RiskConfig):
        self.ex = exchange
        self.symbol = symbol
        self.risk = risk
        self.ex.load_markets()
        self.market = self.ex.market(symbol)
        self.contract_size = float(self.market.get("contractSize") or 1.0)
        min_contracts = (self.market.get("limits", {}).get("amount", {}) or {}).get("min") or 0
        self.min_amount = float(min_contracts) * self.contract_size
        self._setup_account()

    def _setup_account(self) -> None:
        lev = int(self.risk.max_leverage)
        try:
            self.ex.set_margin_mode(self.risk.margin_mode, self.symbol, {"lever": lev})
        except Exception as e:  # niet elke exchange ondersteunt dit / al ingesteld
            log.warning("set_margin_mode: %s", e)
        try:
            self.ex.set_leverage(lev, self.symbol, {"mgnMode": self.risk.margin_mode, "marginMode": self.risk.margin_mode})
        except Exception as e:
            log.warning("set_leverage: %s", e)

    # ------------------------------------------------------------ helpers
    def _contracts(self, amount_btc: float) -> float:
        return float(self.ex.amount_to_precision(self.symbol, amount_btc / self.contract_size))

    def _px(self, price: float) -> float:
        return float(self.ex.price_to_precision(self.symbol, price))

    def round_amount(self, amount: float) -> float:
        try:
            return self._contracts(amount) * self.contract_size
        except ccxt.InvalidOrder:
            return 0.0

    def balance(self) -> float:
        bal = self.ex.fetch_balance()
        quote = self.market["settle"] or self.market["quote"]
        return float(bal.get("total", {}).get(quote) or 0.0)

    def apply_pnl(self, pnl: float) -> None:
        pass  # de exchange houdt de echte balans bij

    def _close_side(self, side: str) -> str:
        return "sell" if side == "long" else "buy"

    def _stop(self, side: str, contracts: float, price: float) -> str:
        order = self.ex.create_order(self.symbol, "market", self._close_side(side), contracts, None,
                                     {"reduceOnly": True, "stopLossPrice": self._px(price)})
        return str(order["id"])

    def _limit_exit(self, side: str, contracts: float, price: float) -> str:
        order = self.ex.create_order(self.symbol, "limit", self._close_side(side), contracts, self._px(price),
                                     {"reduceOnly": True})
        return str(order["id"])

    def _cancel(self, order_id: str | None, trigger: bool = False) -> None:
        if not order_id:
            return
        for params in (({"stop": True, "trigger": True}, {}) if trigger else ({}, {"stop": True, "trigger": True})):
            try:
                self.ex.cancel_order(order_id, self.symbol, params)
                return
            except ccxt.OrderNotFound:
                continue
            except Exception as e:
                log.debug("cancel %s met %s: %s", order_id, params, e)

    def _position_contracts(self) -> float:
        for p in self.ex.fetch_positions([self.symbol]):
            if p.get("symbol") == self.symbol and abs(float(p.get("contracts") or 0)) > 0:
                return abs(float(p["contracts"]))
        return 0.0

    def _protect(self, trade: dict, contracts: float) -> dict:
        """Plaatst SL + winstdoelen voor een net gevulde positie."""
        side, ids = trade["side"], {"contracts": contracts}
        try:
            ids["sl"] = self._stop(side, contracts, trade["stop_loss"])
        except Exception as e:
            log.error("STOP-LOSS PLAATSEN MISLUKT (%s) - positie wordt direct gesloten", e)
            self.ex.create_order(self.symbol, "market", self._close_side(side), contracts, None, {"reduceOnly": True})
            raise
        lvl = partial_level(trade, self.risk)
        c1 = float(self.ex.amount_to_precision(self.symbol, contracts * partial_fraction(trade, self.risk))) if lvl else 0.0
        try:
            if lvl and 0 < c1 < contracts:
                ids["tp1"], ids["tp1_contracts"] = self._limit_exit(side, c1, lvl), c1
                ids["tp"] = self._limit_exit(side, float(self.ex.amount_to_precision(self.symbol, contracts - c1)),
                                             trade["take_profit"])
            else:
                ids["tp"] = self._limit_exit(side, contracts, trade["take_profit"])
        except Exception as e:
            log.warning("take-profit plaatsen mislukt (%s); positie blijft beschermd door SL", e)
        return ids

    # ------------------------------------------------------------- orders
    def funding_rate(self, now_ms):
        c = getattr(self, "_funding_cache", None)
        if c and now_ms - c[0] < 300_000:
            return c[1]
        try:
            rate = self.ex.fetch_funding_rate(self.symbol).get("fundingRate")
        except Exception:
            return c[1] if c else None
        self._funding_cache = (now_ms, rate)
        return rate

    def last_price(self, now_ms):
        return float(self.ex.fetch_ticker(self.symbol)["last"])

    def _post_only_price(self, side: str, entry: float | None) -> float:
        t = self.ex.fetch_ticker(self.symbol)
        best = float((t.get("bid") if side == "long" else t.get("ask")) or t["last"])
        if entry is not None and ((side == "long" and entry < best) or (side == "short" and entry > best)):
            return self._px(entry)      # terugval-entry: wachten op een betere prijs
        return self._px(best)

    def reprice(self, trade, now_ms, timeout_min):
        ids = dict(trade["order_ids"])
        contracts = ids.get("contracts_req") or self._contracts(trade["amount"])
        price = self._post_only_price(trade["side"], None)
        try:
            order = self.ex.create_order(self.symbol, "limit", "buy" if trade["side"] == "long" else "sell",
                                         contracts, price, {"postOnly": True})
        except Exception as e:
            log.warning("herprijzen mislukt: %s", e)
            return None
        ids.update(entry=str(order["id"]), contracts_req=contracts)
        return {"limit": price, "deadline": now_ms + timeout_min * 60_000, "order_ids": ids}

    def cancel_entry(self, trade):
        self._cancel((trade.get("order_ids") or {}).get("entry"))

    def move_stop(self, trade, new_sl):
        """Nieuwe stop eerst plaatsen, dan de oude annuleren (nooit zonder stop)."""
        ids = dict(trade["order_ids"])
        contracts = ids.get("contracts") or self._contracts(trade.get("remaining_amount") or trade["amount"])
        new_id = self._stop(trade["side"], contracts, new_sl)
        self._cancel(ids.get("sl"), trigger=True)
        ids["sl"] = new_id
        return {"order_ids": ids, "stop_loss": self._px(new_sl)}

    def reconcile(self, trade, now_ms):
        """Database vs exchange. Herstelt een ontbrekende stop en adopteert een onbekende positie."""
        notes: list[str] = []
        pos = next((p for p in self.ex.fetch_positions([self.symbol])
                    if p.get("symbol") == self.symbol and abs(float(p.get("contracts") or 0)) > 0), None)
        if trade is None:
            if pos is None:
                return {}
            side = "long" if (pos.get("side") or "long") == "long" else "short"
            contracts = abs(float(pos["contracts"]))
            entry = float(pos.get("entryPrice") or self.last_price(now_ms))
            s = 1 if side == "long" else -1
            sl = entry * (1 - s * self.risk.max_sl_distance_pct / 100)
            tp = entry * (1 + s * 2 * self.risk.max_sl_distance_pct / 100)
            ids = {"contracts": contracts, "sl": self._stop(side, contracts, sl)}
            return {"adopt": {"side": side, "entry_price": entry, "amount": contracts * self.contract_size,
                              "stop_loss": self._px(sl), "take_profit": self._px(tp), "order_ids": ids}}
        if trade["status"] != "open" or pos is None:
            return {}      # pending of offline gesloten: poll() handelt dat af
        ids = dict(trade["order_ids"])
        open_ids = set()
        for params in ({"stop": True, "trigger": True}, {}):
            try:
                open_ids |= {str(o["id"]) for o in self.ex.fetch_open_orders(self.symbol, params=params)}
            except Exception as e:
                log.debug("fetch_open_orders %s: %s", params, e)
        if ids.get("sl") not in open_ids:
            contracts = abs(float(pos["contracts"]))
            ids["sl"] = self._stop(trade["side"], contracts, trade["stop_loss"])
            ids["contracts"] = contracts
            notes.append(f"stop-loss van trade #{trade['id']} ontbrak en is opnieuw geplaatst op {trade['stop_loss']:.2f}")
        return {"notes": notes, "order_ids": ids} if notes else {}

    def place_entry(self, side, amount, entry, sl, tp, trade_stub, now_ms, order_type=None, timeout_min=None):
        contracts = self._contracts(amount)
        open_side = "buy" if side == "long" else "sell"
        if (order_type or self.risk.order_type) == "market":
            order = self.ex.create_order(self.symbol, "market", open_side, contracts)
            time.sleep(1)
            try:
                order = self.ex.fetch_order(order["id"], self.symbol)
            except Exception:
                pass
            price = float(order.get("average") or order.get("price") or self.ex.fetch_ticker(self.symbol)["last"])
            filled = float(order.get("filled") or contracts)
            ids = self._protect({**trade_stub, "entry_price": price}, filled)
            ids["entry"] = str(order["id"])
            fee = float((order.get("fee") or {}).get("cost") or price * filled * self.contract_size * self.risk.taker_fee_pct / 100)
            return {"status": "open", "price": price, "amount": filled * self.contract_size, "fee": fee,
                    "time": now_ms, "order_ids": ids}
        price = self._post_only_price(side, entry)
        order = self.ex.create_order(self.symbol, "limit", open_side, contracts, price, {"postOnly": True})
        return {"status": "pending", "limit": price, "amount": contracts * self.contract_size, "fee": 0.0,
                "deadline": now_ms + (timeout_min or self.risk.entry_timeout_minutes) * 60_000,
                "order_ids": {"entry": str(order["id"]), "contracts_req": contracts}}

    def poll(self, trade, now_ms):
        if trade["status"] == "pending":
            return self._poll_pending(trade, now_ms)
        return self._poll_open(trade, now_ms)

    def _poll_pending(self, trade, now_ms) -> dict:
        ids = dict(trade["order_ids"])
        o = self.ex.fetch_order(ids["entry"], self.symbol)
        filled = float(o.get("filled") or 0)
        done = o.get("status") == "closed"
        if not done and now_ms < trade["entry_deadline"] and o.get("status") == "open":
            return {}
        if not done and o.get("status") == "open":
            self._cancel(ids["entry"])
            o = self.ex.fetch_order(ids["entry"], self.symbol)
            filled = float(o.get("filled") or 0)
        if filled <= 0:
            log.info("Limit-order niet gevuld (%s) - geannuleerd", o.get("status"))
            return {"status": "cancelled"}
        price = float(o.get("average") or o.get("price") or trade["entry_limit"])
        stub = {**trade, "entry_price": price}
        ids.update(self._protect(stub, filled))
        amount = filled * self.contract_size
        fee = float((o.get("fee") or {}).get("cost") or price * amount * self.risk.maker_fee_pct / 100)
        return {"status": "open", "entry_price": price, "entry_time": now_ms, "amount": amount,
                "remaining_amount": amount, "fees": (trade["fees"] or 0) + fee, "best_price": price,
                "order_ids": ids}

    def _poll_open(self, trade, now_ms) -> dict:
        ids = dict(trade["order_ids"])
        upd: dict[str, Any] = {}
        contracts = self._position_contracts()
        if contracts == 0:
            self._cancel(ids.get("sl"), trigger=True)
            self._cancel(ids.get("tp1"))
            self._cancel(ids.get("tp"))
            upd["exit"] = self._exit_from_fills(trade, now_ms)
            return upd
        s = sgn_of(trade)
        last = float(self.ex.fetch_ticker(self.symbol)["last"])
        best = trade.get("best_price") or trade["entry_price"]
        best = max(best, last) if s > 0 else min(best, last)
        upd["best_price"] = best
        # eerste winstname gevuld?
        if ids.get("tp1") and not trade.get("partial_done") and contracts < ids["contracts"] - 1e-9:
            part_c = ids["contracts"] - contracts
            lvl = partial_level(trade, self.risk) or last
            part = part_c * self.contract_size
            new_sl = breakeven_price(trade, self.risk.taker_fee_pct)
            new_id = self._stop(trade["side"], contracts, new_sl)
            self._cancel(ids.get("sl"), trigger=True)
            ids.update(sl=new_id, contracts=contracts, partial_time=now_ms)
            upd.update(partial_done=1, partial_price=lvl, partial_pnl=(trade.get("partial_pnl") or 0) + s * (lvl - trade["entry_price"]) * part,
                       fees=(trade["fees"] or 0) + lvl * part * self.risk.maker_fee_pct / 100,
                       remaining_amount=contracts * self.contract_size, stop_loss=self._px(new_sl),
                       breakeven_done=1, order_ids=ids)
            log.info("Eerste winstname gevuld (%.4f BTC @ %.2f), stop naar break-even", part, lvl)
            return upd
        if trade.get("partial_done"):
            trail = best - s * trail_distance_r(trade, self.risk) * r_unit(trade)
            if s * (trail - trade["stop_loss"]) > 0.2 * r_unit(trade):   # niet bij elke tik verplaatsen
                new_id = self._stop(trade["side"], contracts, trail)
                self._cancel(ids.get("sl"), trigger=True)
                ids["sl"] = new_id
                upd.update(stop_loss=self._px(trail), order_ids=ids)
                log.info("Trailing stop verplaatst naar %.2f", trail)
        elif not ids.get("tp1") and not trade["breakeven_done"]:
            trig = breakeven_trigger(trade)
            if trig is not None and ((last >= trig) if s > 0 else (last <= trig)):
                new_sl = breakeven_price(trade, self.risk.taker_fee_pct)
                new_id = self._stop(trade["side"], contracts, new_sl)
                self._cancel(ids.get("sl"), trigger=True)
                ids["sl"] = new_id
                upd.update(stop_loss=self._px(new_sl), breakeven_done=1, order_ids=ids)
                log.info("Stop verplaatst naar break-even %.2f", new_sl)
        return upd

    def _exit_from_fills(self, trade, now_ms) -> dict:
        close_side = self._close_side(trade["side"])
        after = trade["order_ids"].get("partial_time") or trade["entry_time"]
        try:
            fills = [f for f in self.ex.fetch_my_trades(self.symbol, since=trade["entry_time"])
                     if f["side"] == close_side and f["timestamp"] > after]
        except Exception as e:
            log.warning("fetch_my_trades: %s", e)
            fills = []
        if fills:
            qty = sum(f["amount"] for f in fills)
            price = sum(f["price"] * f["amount"] for f in fills) / qty
            fee = sum(float((f.get("fee") or {}).get("cost") or 0) for f in fills)
            ts = max(f["timestamp"] for f in fills)
        else:
            price, fee, ts = float(self.ex.fetch_ticker(self.symbol)["last"]), 0.0, now_ms
        d_sl, d_tp = abs(price - trade["stop_loss"]), abs(price - trade["take_profit"])
        if d_tp < d_sl:
            reason = "take_profit"
        elif trade.get("partial_done") and sgn_of(trade) * (trade["stop_loss"] - trade["entry_price"]) > 0:
            reason = "trailing_stop"
        else:
            reason = "breakeven" if trade["breakeven_done"] else "stop_loss"
        funding = None
        try:   # echte funding-betalingen tijdens de trade (positief bedrag = ontvangen)
            hist = self.ex.fetch_funding_history(self.symbol, since=trade["entry_time"])
            funding = -sum(float(h.get("amount") or 0) for h in hist if h.get("timestamp", 0) <= ts)
        except Exception as e:
            log.debug("funding history: %s", e)
        return {"price": price, "time": ts, "reason": reason, "fee": fee, "funding": funding}

    def close(self, trade, now_ms, reason):
        ids = trade["order_ids"]
        if trade["status"] == "pending":
            self._cancel(ids.get("entry"))
        contracts = self._position_contracts()
        if contracts > 0:
            self.ex.create_order(self.symbol, "market", self._close_side(trade["side"]), contracts, None,
                                 {"reduceOnly": True})
        self._cancel(ids.get("sl"), trigger=True)
        self._cancel(ids.get("tp1"))
        self._cancel(ids.get("tp"))
        time.sleep(1)
        ex = self._exit_from_fills(trade, now_ms)
        ex["reason"] = reason
        return ex

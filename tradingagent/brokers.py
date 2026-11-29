"""Brokers: PaperBroker (simulatie op echte koersen) en CcxtBroker (testnet/live).

Hoeveelheden zijn altijd in BTC. De CcxtBroker rekent intern om naar contracten.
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


def breakeven_price(trade: dict, fee_pct: float) -> float:
    """Break-even inclusief round-trip fees."""
    sgn = 1 if trade["side"] == "long" else -1
    return trade["entry_price"] * (1 + sgn * 2 * fee_pct / 100)


def breakeven_trigger(trade: dict) -> float | None:
    if not trade.get("breakeven_at_r"):
        return None
    sgn = 1 if trade["side"] == "long" else -1
    risk = abs(trade["entry_price"] - trade["initial_stop_loss"])
    return trade["entry_price"] + sgn * trade["breakeven_at_r"] * risk


class Broker:
    min_amount: float = 0.0001

    def balance(self) -> float: ...
    def round_amount(self, amount: float) -> float: ...
    def open(self, side: str, amount: float, sl: float, tp: float, now_ms: int) -> dict: ...
    def poll(self, trade: dict, now_ms: int) -> dict: ...
    def close(self, trade: dict, now_ms: int, reason: str) -> dict: ...
    def apply_pnl(self, pnl: float) -> None: ...


# ======================================================================= paper
class PaperBroker(Broker):
    """Simuleert fills candle-voor-candle op 1m data. Als SL en TP in dezelfde
    candle geraakt worden, neemt de simulatie (conservatief) aan dat de SL eerst ging."""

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

    def _fill(self, price: float, side: str, opening: bool) -> float:
        buy = (side == "long") == opening
        slip = self.risk.slippage_pct / 100
        return price * (1 + slip) if buy else price * (1 - slip)

    def open(self, side, amount, sl, tp, now_ms):
        price = self._fill(self.market.last_price(now_ms), side, opening=True)
        fee = price * amount * self.risk.taker_fee_pct / 100
        return {"price": price, "amount": amount, "fee": fee, "order_ids": {"checked_until": now_ms}}

    def poll(self, trade, now_ms):
        """Loopt de 1m candles sinds de laatste check af. Retourneert updates en evt. exit."""
        since = trade["order_ids"].get("checked_until", trade["entry_time"])
        # de candle waarin de entry viel telt mee vanaf de volgende minuut
        start = since - since % 60_000
        candles = self.market.candles("1m", start, now_ms)
        candles = candles[candles["ts"] + 60_000 > since]
        sl, be_done = trade["stop_loss"], bool(trade["breakeven_done"])
        trigger = breakeven_trigger(trade)
        long = trade["side"] == "long"
        updates: dict[str, Any] = {}
        checked = since
        for _, c in candles.iterrows():
            hit_sl = c["low"] <= sl if long else c["high"] >= sl
            hit_tp = c["high"] >= trade["take_profit"] if long else c["low"] <= trade["take_profit"]
            exit_ts = int(c["ts"]) + 60_000
            if hit_sl:
                # gap door de stop heen -> fill op open
                px = min(sl, c["open"]) if long else max(sl, c["open"])
                reason = "breakeven" if be_done else "stop_loss"
                updates.update(stop_loss=sl, breakeven_done=int(be_done))
                updates["exit"] = self._exit(trade, px, exit_ts, reason)
                return updates
            if hit_tp:
                updates.update(stop_loss=sl, breakeven_done=int(be_done))
                updates["exit"] = self._exit(trade, trade["take_profit"], exit_ts, "take_profit", slip=False)
                return updates
            if not be_done and trigger is not None and (c["high"] >= trigger if long else c["low"] <= trigger):
                be_done = True
                sl = breakeven_price(trade, self.risk.taker_fee_pct)
            checked = exit_ts
        updates.update(stop_loss=sl, breakeven_done=int(be_done))
        updates["order_ids"] = {**trade["order_ids"], "checked_until": max(checked, since)}
        return updates

    def _exit(self, trade, price, ts, reason, slip=True) -> dict:
        px = self._fill(price, trade["side"], opening=False) if slip else price
        fee = px * trade["amount"] * self.risk.taker_fee_pct / 100
        return {"price": px, "time": ts, "reason": reason, "fee": fee}

    def close(self, trade, now_ms, reason):
        return self._exit(trade, self.market.last_price(now_ms), now_ms, reason)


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

    def _conditional(self, kind: str, side: str, contracts: float, price: float) -> str:
        close_side = "sell" if side == "long" else "buy"
        params = {"reduceOnly": True, ("stopLossPrice" if kind == "sl" else "takeProfitPrice"): price}
        order = self.ex.create_order(self.symbol, "market", close_side, contracts, None, params)
        return str(order["id"])

    def _cancel(self, order_id: str | None) -> None:
        if not order_id:
            return
        for params in ({"stop": True, "trigger": True}, {}):
            try:
                self.ex.cancel_order(order_id, self.symbol, params)
                return
            except ccxt.OrderNotFound:
                return
            except Exception as e:
                log.debug("cancel %s met %s: %s", order_id, params, e)

    def _position_contracts(self) -> float:
        for p in self.ex.fetch_positions([self.symbol]):
            if p.get("symbol") == self.symbol and abs(float(p.get("contracts") or 0)) > 0:
                return abs(float(p["contracts"]))
        return 0.0

    # ------------------------------------------------------------- orders
    def open(self, side, amount, sl, tp, now_ms):
        contracts = self._contracts(amount)
        order = self.ex.create_order(self.symbol, "market", "buy" if side == "long" else "sell", contracts)
        time.sleep(1)
        try:
            order = self.ex.fetch_order(order["id"], self.symbol)
        except Exception:
            pass
        price = float(order.get("average") or order.get("price") or self.ex.fetch_ticker(self.symbol)["last"])
        filled = float(order.get("filled") or contracts)
        ids = {"entry": str(order["id"]), "contracts": filled}
        try:
            ids["sl"] = self._conditional("sl", side, filled, float(self.ex.price_to_precision(self.symbol, sl)))
        except Exception as e:
            log.error("STOP-LOSS PLAATSEN MISLUKT (%s) - positie wordt direct gesloten", e)
            self.ex.create_order(self.symbol, "market", "sell" if side == "long" else "buy", filled, None,
                                 {"reduceOnly": True})
            raise
        try:
            ids["tp"] = self._conditional("tp", side, filled, float(self.ex.price_to_precision(self.symbol, tp)))
        except Exception as e:
            log.warning("take-profit plaatsen mislukt (%s); positie blijft beschermd door SL", e)
        fee = float((order.get("fee") or {}).get("cost") or price * filled * self.contract_size * self.risk.taker_fee_pct / 100)
        return {"price": price, "amount": filled * self.contract_size, "fee": fee, "order_ids": ids}

    def poll(self, trade, now_ms):
        ids = dict(trade["order_ids"])
        updates: dict[str, Any] = {}
        if self._position_contracts() == 0:
            self._cancel(ids.get("sl"))
            self._cancel(ids.get("tp"))
            updates["exit"] = self._exit_from_fills(trade, now_ms)
            return updates
        trigger = breakeven_trigger(trade)
        if not trade["breakeven_done"] and trigger is not None:
            last = float(self.ex.fetch_ticker(self.symbol)["last"])
            if (last >= trigger) if trade["side"] == "long" else (last <= trigger):
                new_sl = float(self.ex.price_to_precision(self.symbol, breakeven_price(trade, self.risk.taker_fee_pct)))
                new_id = self._conditional("sl", trade["side"], ids["contracts"], new_sl)
                self._cancel(ids.get("sl"))
                ids["sl"] = new_id
                updates.update(stop_loss=new_sl, breakeven_done=1, order_ids=ids)
                log.info("Stop verplaatst naar break-even %.2f", new_sl)
        return updates

    def _exit_from_fills(self, trade, now_ms) -> dict:
        close_side = "sell" if trade["side"] == "long" else "buy"
        try:
            fills = [f for f in self.ex.fetch_my_trades(self.symbol, since=trade["entry_time"])
                     if f["side"] == close_side and f["timestamp"] > trade["entry_time"]]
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
        reason = "take_profit" if d_tp < d_sl else ("breakeven" if trade["breakeven_done"] else "stop_loss")
        return {"price": price, "time": ts, "reason": reason, "fee": fee}

    def close(self, trade, now_ms, reason):
        ids = trade["order_ids"]
        contracts = self._position_contracts()
        if contracts > 0:
            self.ex.create_order(self.symbol, "market", "sell" if trade["side"] == "long" else "buy",
                                 contracts, None, {"reduceOnly": True})
        self._cancel(ids.get("sl"))
        self._cancel(ids.get("tp"))
        time.sleep(1)
        ex = self._exit_from_fills(trade, now_ms)
        ex["reason"] = reason
        return ex

"""Marktdata: live via ccxt of historisch (backtest). Levert alleen GESLOTEN candles."""
from __future__ import annotations

import logging
import os
import time

import ccxt
import pandas as pd

from .config import TIMEFRAMES, ExchangeConfig

log = logging.getLogger(__name__)

TF_MS = {
    "1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
    "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000, "1w": 604_800_000,
}


def make_exchange(cfg: ExchangeConfig, authenticated: bool = False) -> ccxt.Exchange:
    """Maakt een ccxt exchange-object. Sleutels alleen uit omgevingsvariabelen."""
    klass = getattr(ccxt, cfg.id)
    opts: dict = {"enableRateLimit": True, "options": {"defaultType": "swap"}}
    if authenticated:
        key, secret = os.getenv("EXCHANGE_API_KEY"), os.getenv("EXCHANGE_API_SECRET")
        if not key or not secret:
            raise RuntimeError("EXCHANGE_API_KEY en EXCHANGE_API_SECRET moeten gezet zijn voor testnet/live")
        opts.update(apiKey=key, secret=secret)
        if os.getenv("EXCHANGE_API_PASSWORD"):
            opts["password"] = os.getenv("EXCHANGE_API_PASSWORD")
    ex = klass(opts)
    # Proxy / eigen CA-bundle ondersteunen (bijv. in bedrijfsnetwerken of containers)
    proxy = os.getenv("HTTPS_PROXY") or os.getenv("https_proxy")
    if proxy:
        ex.https_proxy = proxy
    ca = os.getenv("CCXT_CA_BUNDLE") or os.getenv("REQUESTS_CA_BUNDLE")
    if ca:
        ex.verify = ca
    if cfg.mode == "testnet":
        ex.set_sandbox_mode(True)
    return ex


def ohlcv_to_frame(rows: list[list]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df = df.drop_duplicates("ts").sort_values("ts")
    df["ts"] = df["ts"].astype("int64")
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = df[c].astype(float)
    return df.set_index("ts", drop=False)


def closed_only(df: pd.DataFrame, tf: str, now_ms: int) -> pd.DataFrame:
    return df[df["ts"] + TF_MS[tf] <= now_ms]


class MarketData:
    """Interface."""

    def frames(self, now_ms: int) -> dict[str, pd.DataFrame]:
        raise NotImplementedError

    def candles(self, tf: str, since_ms: int, until_ms: int) -> pd.DataFrame:
        raise NotImplementedError

    def last_price(self, now_ms: int) -> float:
        raise NotImplementedError

    def now_ms(self) -> int:
        return int(time.time() * 1000)


class LiveMarketData(MarketData):
    def __init__(self, exchange: ccxt.Exchange, symbol: str, limit: int = 300):
        self.ex = exchange
        self.symbol = symbol
        self.limit = limit
        self._cache: dict[str, pd.DataFrame] = {}

    def _fetch(self, tf: str, since: int | None = None, limit: int | None = None) -> pd.DataFrame:
        for attempt in range(4):
            try:
                rows = self.ex.fetch_ohlcv(self.symbol, tf, since=since, limit=limit or self.limit)
                return ohlcv_to_frame(rows)
            except (ccxt.NetworkError, ccxt.ExchangeNotAvailable) as e:
                wait = 2 ** attempt
                log.warning("fetch_ohlcv %s mislukt (%s), opnieuw over %ss", tf, e, wait)
                time.sleep(wait)
        raise RuntimeError(f"Kon {tf} candles niet ophalen")

    def frames(self, now_ms: int) -> dict[str, pd.DataFrame]:
        out = {}
        for tf in TIMEFRAMES:
            cached = self._cache.get(tf)
            # alleen opnieuw ophalen als er sinds de laatste gesloten candle een nieuwe gesloten is
            if cached is None or cached.empty or cached["ts"].iloc[-1] + 2 * TF_MS[tf] <= now_ms:
                self._cache[tf] = self._fetch(tf)
            out[tf] = closed_only(self._cache[tf], tf, now_ms)
        return out

    def candles(self, tf: str, since_ms: int, until_ms: int) -> pd.DataFrame:
        parts, cursor = [], since_ms
        while cursor < until_ms:
            df = self._fetch(tf, since=cursor, limit=300)
            if df.empty:
                break
            parts.append(df)
            nxt = int(df["ts"].iloc[-1]) + TF_MS[tf]
            if nxt <= cursor:
                break
            cursor = nxt
        if not parts:
            return ohlcv_to_frame([])
        df = pd.concat(parts)
        df = df[~df.index.duplicated()]
        return closed_only(df[(df["ts"] >= since_ms) & (df["ts"] < until_ms)], tf, until_ms)

    def last_price(self, now_ms: int) -> float:
        t = self.ex.fetch_ticker(self.symbol)
        return float(t["last"])


class HistoricalMarketData(MarketData):
    """Voor backtests: alle candles staan vooraf in geheugen; tijd wordt van buitenaf gezet."""

    def __init__(self, data: dict[str, pd.DataFrame]):
        self.data = data
        self.clock_ms = 0

    def now_ms(self) -> int:
        return self.clock_ms

    def frames(self, now_ms: int) -> dict[str, pd.DataFrame]:
        return {tf: closed_only(df, tf, now_ms).tail(400) for tf, df in self.data.items()}

    def candles(self, tf: str, since_ms: int, until_ms: int) -> pd.DataFrame:
        df = self.data[tf]
        df = df[(df["ts"] >= since_ms) & (df["ts"] < until_ms)]
        return closed_only(df, tf, min(until_ms, self.clock_ms))

    def last_price(self, now_ms: int) -> float:
        df = closed_only(self.data["1m"], "1m", now_ms)
        return float(df["close"].iloc[-1])


def download_history(exchange: ccxt.Exchange, symbol: str, start_ms: int, end_ms: int) -> dict[str, pd.DataFrame]:
    """Haalt per timeframe historie op inclusief warm-up (300 candles voor start)."""
    md = LiveMarketData(exchange, symbol)
    out = {}
    for tf in TIMEFRAMES:
        warm = start_ms - 300 * TF_MS[tf]
        log.info("Download %s ...", tf)
        out[tf] = md.candles(tf, warm, end_ms)
    return out

"""Marktdata: live via ccxt of historisch (backtest). Levert alleen GESLOTEN candles."""
from __future__ import annotations

import logging
import os
import time

import ccxt
import numpy as np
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


# ------------------------------------------------------------ futures-data
def series_frame(rows: list[tuple[int, float]]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=["ts", "value"]).dropna().drop_duplicates("ts").sort_values("ts")
    df["ts"] = df["ts"].astype("int64")
    return df.reset_index(drop=True)


def futures_snapshot(fut: dict[str, pd.DataFrame], now_ms: int, current_funding: float | None = None) -> dict:
    """Funding, verandering open interest (4u) en long/short-verhouding (z-score) op tijdstip now.
    Uurdata telt pas mee als het uur voorbij is (geen blik in de toekomst)."""
    out: dict = {}
    f = fut.get("funding")
    if current_funding is not None:
        out["funding_rate"] = float(current_funding)
    elif f is not None and not f.empty:
        f = f[f["ts"] <= now_ms]
        if not f.empty:
            out["funding_rate"] = float(f["value"].iloc[-1])
    oi = fut.get("oi")
    if oi is not None and not oi.empty:
        oi = oi[oi["ts"] + 3_600_000 <= now_ms]
        if len(oi) >= 5 and oi["value"].iloc[-5] > 0:
            out["oi_change_pct"] = round(float(oi["value"].iloc[-1] / oi["value"].iloc[-5] - 1) * 100, 3)
    ls = fut.get("ls")
    if ls is not None and not ls.empty:
        ls = ls[ls["ts"] + 3_600_000 <= now_ms].tail(100)
        if len(ls) >= 24:
            last, std = float(ls["value"].iloc[-1]), float(ls["value"].std())
            out["ls_ratio"] = round(last, 3)
            out["ls_z"] = round((last - float(ls["value"].mean())) / std, 3) if std > 0 else 0.0
    return out


def fetch_futures_history(ex: ccxt.Exchange, symbol: str, since_ms: int, until_ms: int) -> dict[str, pd.DataFrame]:
    """Historische funding (8u), open interest en long/short-verhouding (1u). Wat de exchange
    niet ondersteunt blijft leeg; de Chart Agent rekent dan zonder dat onderdeel."""
    def paginate(fetch, key):
        rows, cursor = [], since_ms
        for _ in range(400):
            try:
                batch = fetch(cursor)
            except Exception as e:
                log.warning("futures-data %s niet beschikbaar: %s", key, e)
                break
            if not batch:
                break
            rows += [(int(b["timestamp"]), b.get(key)) for b in batch if b.get(key) is not None]
            nxt = int(batch[-1]["timestamp"]) + 1
            if nxt <= cursor or nxt >= until_ms:
                break
            cursor = nxt
        return series_frame([r for r in rows if r[0] < until_ms])

    try:
        cs = float(ex.market(symbol).get("contractSize") or 1.0)
    except Exception:
        cs = 1.0
    return {
        "contract_size": cs,
        "funding": paginate(lambda c: ex.fetch_funding_rate_history(symbol, since=c, limit=100), "fundingRate"),
        "oi": paginate(lambda c: ex.fetch_open_interest_history(symbol, "1h", since=c, limit=100), "openInterestAmount"),
        "ls": paginate(lambda c: ex.fetch_long_short_ratio_history(symbol, "1h", since=c, limit=100), "longShortRatio"),
    }


class MarketData:
    """Interface."""

    def frames(self, now_ms: int) -> dict[str, pd.DataFrame]:
        raise NotImplementedError

    def candles(self, tf: str, since_ms: int, until_ms: int) -> pd.DataFrame:
        raise NotImplementedError

    def last_price(self, now_ms: int) -> float:
        raise NotImplementedError

    def futures(self, now_ms: int) -> dict | None:
        return None

    def funding_rate_at(self, ts_ms: int) -> float | None:
        return None

    def liquidation_map(self, now_ms: int, price: float, h1: pd.DataFrame | None) -> dict | None:
        from .liquidity import estimate_liquidation_map
        oi, cs = self.oi_history(now_ms)
        return estimate_liquidation_map(h1, oi, now_ms, price, contract_size=cs)

    def oi_history(self, now_ms: int) -> tuple[pd.DataFrame | None, float]:
        return None, 1.0

    def now_ms(self) -> int:
        return int(time.time() * 1000)


class LiveMarketData(MarketData):
    def __init__(self, exchange: ccxt.Exchange, symbol: str, limit: int = 300):
        self.ex = exchange
        self.symbol = symbol
        self.limit = limit
        self._cache: dict[str, pd.DataFrame] = {}
        self._fut_cache: tuple[int, dict] | None = None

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

    def oi_history(self, now_ms: int) -> tuple[pd.DataFrame | None, float]:
        """Open interest per uur over de laatste ~7 dagen (15 min gecachet)."""
        c = getattr(self, "_oi_cache", None)
        if c and now_ms - c[0] < 900_000:
            return c[1], c[2]
        rows, cursor = [], now_ms - 170 * 3_600_000
        try:
            for _ in range(5):
                batch = self.ex.fetch_open_interest_history(self.symbol, "1h", since=cursor, limit=100)
                if not batch:
                    break
                rows += [(int(b["timestamp"]), b.get("openInterestAmount")) for b in batch]
                nxt = int(batch[-1]["timestamp"]) + 1
                if nxt <= cursor or nxt >= now_ms:
                    break
                cursor = nxt
            cs = float(self.ex.market(self.symbol).get("contractSize") or 1.0)
        except Exception as e:
            log.debug("oi-historie: %s", e)
            return (c[1], c[2]) if c else (None, 1.0)
        df = series_frame(rows)
        self._oi_cache = (now_ms, df, cs)
        return df, cs

    def funding_rate_at(self, ts_ms: int) -> float | None:
        """Actuele funding rate (5 min gecachet)."""
        c = getattr(self, "_funding_cache", None)
        if c and ts_ms - c[0] < 300_000:
            return c[1]
        try:
            rate = self.ex.fetch_funding_rate(self.symbol).get("fundingRate")
        except Exception as e:
            log.debug("funding rate: %s", e)
            return c[1] if c else None
        self._funding_cache = (ts_ms, rate)
        return rate

    def futures(self, now_ms: int) -> dict | None:
        """Live futures-data, 5 minuten gecachet. Bij een fout: laatste bekende waarde of None."""
        if self._fut_cache and now_ms - self._fut_cache[0] < 300_000:
            return self._fut_cache[1]
        fut: dict[str, pd.DataFrame] = {}
        funding = None
        try:
            funding = self.ex.fetch_funding_rate(self.symbol).get("fundingRate")
        except Exception as e:
            log.debug("funding: %s", e)
        try:
            fut["oi"] = series_frame([(int(r["timestamp"]), r.get("openInterestAmount")) for r in
                                      self.ex.fetch_open_interest_history(self.symbol, "1h", limit=10)])
        except Exception as e:
            log.debug("open interest: %s", e)
        try:
            fut["ls"] = series_frame([(int(r["timestamp"]), r.get("longShortRatio")) for r in
                                      self.ex.fetch_long_short_ratio_history(self.symbol, "1h", limit=100)])
        except Exception as e:
            log.debug("long/short: %s", e)
        snap = futures_snapshot(fut, now_ms, current_funding=funding) or None
        if snap is None and self._fut_cache:
            return self._fut_cache[1]
        self._fut_cache = (now_ms, snap)
        return snap


class HistoricalMarketData(MarketData):
    """Voor backtests: alle candles staan vooraf in geheugen; tijd wordt van buitenaf gezet."""

    def __init__(self, data: dict[str, pd.DataFrame], futures: dict[str, pd.DataFrame] | None = None):
        self.data = data
        self.fut = futures or {}
        self.clock_ms = 0
        # tijdstempels als numpy-array: zoeken met searchsorted i.p.v. elke stap de hele tabel filteren
        # (maakt backtests over jaren haalbaar)
        self._ts = {tf: df["ts"].to_numpy() for tf, df in data.items()}
        oi = self.fut.get("oi")
        self._oi_ts = oi["ts"].to_numpy() if oi is not None and len(oi) else None

    def _end(self, tf: str, now_ms: int) -> int:
        """Aantal candles van `tf` dat op tijdstip now gesloten is."""
        return int(np.searchsorted(self._ts[tf], now_ms - TF_MS[tf], side="right"))

    def futures(self, now_ms: int) -> dict | None:
        return futures_snapshot(self.fut, now_ms) or None if self.fut else None

    def oi_history(self, now_ms: int) -> tuple[pd.DataFrame | None, float]:
        oi = self.fut.get("oi")
        if oi is None:
            return None, float(self.fut.get("contract_size", 1.0))
        end = int(np.searchsorted(self._oi_ts, now_ms, side="right")) if self._oi_ts is not None else 0
        return oi.iloc[:end], float(self.fut.get("contract_size", 1.0))

    def funding_rate_at(self, ts_ms: int) -> float | None:
        f = self.fut.get("funding")
        if f is None or f.empty:
            return None
        f = f[f["ts"] <= ts_ms]
        return float(f["value"].iloc[-1]) if not f.empty else None

    def now_ms(self) -> int:
        return self.clock_ms

    def frames(self, now_ms: int) -> dict[str, pd.DataFrame]:
        out = {}
        for tf, df in self.data.items():
            end = self._end(tf, now_ms)
            out[tf] = df.iloc[max(0, end - 400):end]
        return out

    def candles(self, tf: str, since_ms: int, until_ms: int) -> pd.DataFrame:
        df = self.data[tf]
        df = df[(df["ts"] >= since_ms) & (df["ts"] < until_ms)]
        return closed_only(df, tf, min(until_ms, self.clock_ms))

    def last_price(self, now_ms: int) -> float:
        end = self._end("1m", now_ms)
        return float(self.data["1m"]["close"].iloc[end - 1])


def download_history(exchange: ccxt.Exchange, symbol: str, start_ms: int, end_ms: int) -> dict[str, pd.DataFrame]:
    """Haalt per timeframe historie op inclusief warm-up (300 candles voor start)."""
    md = LiveMarketData(exchange, symbol)
    out = {}
    for tf in TIMEFRAMES:
        warm = start_ms - 300 * TF_MS[tf]
        log.info("Download %s ...", tf)
        out[tf] = md.candles(tf, warm, end_ms)
    return out

"""Lange historie voor backtests uit de gratis openbare datadump van Binance (data.binance.vision).

Waarom: de live-API van Binance is in sommige landen geblokkeerd en OKX bewaart futures-data
(open interest, long/short) maar kort. De datadump heeft jaren aan candles van de BTCUSDT
perpetual plus open interest, long/short-verhouding (elke 5 min) en funding, als zip-bestanden.

- candles: maandbestanden, voor de lopende maand dagbestanden
- metrics (OI + long/short): dagbestanden
- funding: maandbestanden

Alles wordt gecachet in data/binance/, dus een tweede backtest downloadt niets opnieuw.
"""
from __future__ import annotations

import io
import logging
import time
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

log = logging.getLogger(__name__)
BASE = "https://data.binance.vision/data/futures/um"
SYMBOL = "BTCUSDT"
TIMEFRAMES = ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"]
TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000,
         "4h": 14_400_000, "1d": 86_400_000, "1w": 604_800_000}


def _get(url: str, cache: Path) -> bytes | None:
    if cache.exists():
        return cache.read_bytes() or None
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=60) as r:
                data = r.read()
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_bytes(data)
            return data
        except urllib.error.HTTPError as e:
            if e.code == 404:   # bestaat (nog) niet, bv. vandaag
                return None
            time.sleep(2 ** attempt)
        except Exception:
            time.sleep(2 ** attempt)
    log.warning("download mislukt: %s", url)
    return None


def _csv(data: bytes | None, names: list[str]) -> pd.DataFrame:
    if not data:
        return pd.DataFrame(columns=names)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        raw = z.read(z.namelist()[0])
    first = raw.split(b"\n", 1)[0]
    has_header = any(ch.isalpha() for ch in first.decode(errors="ignore").split(",")[0])
    return pd.read_csv(io.BytesIO(raw), header=0 if has_header else None, names=None if has_header else names)


def _months(start: date, end: date) -> list[date]:
    out, d = [], start.replace(day=1)
    while d <= end:
        out.append(d)
        d = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
    return out


def _days(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


KCOLS = ["open_time", "open", "high", "low", "close", "volume", "close_time", "quote_volume", "count",
         "taker_buy_volume", "taker_buy_quote_volume", "ignore"]


def _klines(tf: str, start: date, end: date, cache: Path, symbol: str = SYMBOL) -> pd.DataFrame:
    today = datetime.now(timezone.utc).date()
    this_month = today.replace(day=1)
    jobs = []
    for m in _months(start, end):
        if m < this_month:
            name = f"{symbol}-{tf}-{m:%Y-%m}.zip"
            jobs.append((f"{BASE}/monthly/klines/{symbol}/{tf}/{name}", cache / "klines" / tf / name))
        else:   # lopende maand: per dag
            for d in _days(m, min(end, today)):
                name = f"{symbol}-{tf}-{d:%Y-%m-%d}.zip"
                jobs.append((f"{BASE}/daily/klines/{symbol}/{tf}/{name}", cache / "klines" / tf / name))
    with ThreadPoolExecutor(8) as pool:
        parts = list(pool.map(lambda j: _csv(_get(*j), KCOLS), jobs))
    df = pd.concat([p for p in parts if len(p)], ignore_index=True) if any(len(p) for p in parts) else pd.DataFrame(columns=KCOLS)
    df = df.rename(columns={"open_time": "ts"})[["ts", "open", "high", "low", "close", "volume"]]
    df["ts"] = pd.to_numeric(df["ts"], errors="coerce")
    df = df.dropna(subset=["ts"])
    df["ts"] = df["ts"].astype("int64")
    df.loc[df["ts"] > 10**14, "ts"] //= 1000          # nieuwere bestanden in microseconden
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = df[c].astype(float)
    df = df.drop_duplicates("ts").sort_values("ts")
    return df.set_index("ts", drop=False)


def binance_symbol(symbol: str) -> str:
    """'ETH/USDT:USDT' -> 'ETHUSDT'."""
    return symbol.split(":")[0].replace("/", "").replace("-", "").upper()


def download_history_binance(start_ms: int, end_ms: int, cache_dir: str | Path = "data/binance",
                             symbol: str = SYMBOL) -> dict[str, pd.DataFrame]:
    """Candles voor alle 8 timeframes (incl. 300 candles warm-up), zelfde vorm als download_history."""
    cache = Path(cache_dir)
    out = {}
    e = datetime.fromtimestamp(end_ms / 1000, tz=timezone.utc).date()
    for tf in TIMEFRAMES:
        warm = start_ms - 300 * TF_MS[tf]
        s = datetime.fromtimestamp(warm / 1000, tz=timezone.utc).date()
        # weekcandles zijn in de dump niet altijd per maand beschikbaar: opbouwen uit dagcandles (week = maandag)
        df = _weekly_from_daily(_klines("1d", s, e, cache, symbol)) if tf == "1w" else _klines(tf, s, e, cache, symbol)
        out[tf] = df[(df["ts"] >= warm) & (df["ts"] < end_ms)]
        log.info("Binance %s: %d candles", tf, len(out[tf]))
    return out


def _weekly_from_daily(d: pd.DataFrame) -> pd.DataFrame:
    if d.empty:
        return d
    day = d["ts"] // 86_400_000
    wk = (day - (day + 3) % 7) * 86_400_000          # 1-1-1970 was een donderdag -> maandag 00:00 UTC
    w = d.assign(wk=wk.values).groupby("wk").agg(open=("open", "first"), high=("high", "max"), low=("low", "min"),
                                                  close=("close", "last"), volume=("volume", "sum")).reset_index()
    w = w.rename(columns={"wk": "ts"})
    w["ts"] = w["ts"].astype("int64")
    return w.set_index("ts", drop=False)


def last_complete_ms(data: dict[str, pd.DataFrame]) -> int:
    """Einde van de beschikbare 1m-data (de dump loopt tot en met gisteren)."""
    return int(data["1m"]["ts"].iloc[-1]) + 60_000


def fetch_futures_history_binance(start_ms: int, end_ms: int, cache_dir: str | Path = "data/binance",
                                  symbol: str = SYMBOL) -> dict:
    """Open interest (BTC) en long/short-verhouding per uur, funding per 8 uur."""
    cache = Path(cache_dir)
    s = datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc).date()
    e = datetime.fromtimestamp(end_ms / 1000, tz=timezone.utc).date()
    jobs = [(f"{BASE}/daily/metrics/{symbol}/{symbol}-metrics-{d:%Y-%m-%d}.zip",
             cache / "metrics" / f"{symbol}-metrics-{d:%Y-%m-%d}.zip") for d in _days(s, e)]
    mcols = ["create_time", "symbol", "sum_open_interest", "sum_open_interest_value", "count_toptrader_long_short_ratio",
             "sum_toptrader_long_short_ratio", "count_long_short_ratio", "sum_taker_long_short_vol_ratio"]
    with ThreadPoolExecutor(8) as pool:
        parts = list(pool.map(lambda j: _csv(_get(*j), mcols), jobs))
    m = pd.concat([p for p in parts if len(p)], ignore_index=True) if any(len(p) for p in parts) else pd.DataFrame(columns=mcols)
    out = {"contract_size": 1.0}   # open interest staat al in de munt zelf
    if len(m):
        m["ts"] = pd.to_datetime(m["create_time"], utc=True).dt.as_unit("ms").astype("int64")
        m = m[m["ts"] % 3_600_000 == 0].sort_values("ts")   # elk heel uur, zoals de live-data
        out["oi"] = pd.DataFrame({"ts": m["ts"].astype("int64"), "value": m["sum_open_interest"].astype(float)}).reset_index(drop=True)
        out["ls"] = pd.DataFrame({"ts": m["ts"].astype("int64"), "value": m["count_long_short_ratio"].astype(float)}).reset_index(drop=True)
    fjobs = [(f"{BASE}/monthly/fundingRate/{symbol}/{symbol}-fundingRate-{mo:%Y-%m}.zip",
              cache / "funding" / f"{symbol}-fundingRate-{mo:%Y-%m}.zip") for mo in _months(s, e)]
    fparts = [_csv(_get(*j), ["calc_time", "funding_interval_hours", "last_funding_rate"]) for j in fjobs]
    f = pd.concat([p for p in fparts if len(p)], ignore_index=True) if any(len(p) for p in fparts) else None
    if f is not None and len(f):
        out["funding"] = pd.DataFrame({"ts": pd.to_numeric(f["calc_time"]).astype("int64"),
                                       "value": f["last_funding_rate"].astype(float)}).sort_values("ts").reset_index(drop=True)
    return out

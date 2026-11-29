"""Technische indicatoren (causaal: elke rij gebruikt alleen data t/m die rij)."""
from __future__ import annotations

import numpy as np
import pandas as pd


def ema(s: pd.Series, n: int) -> pd.Series:
    out = s.ewm(span=n, adjust=False, min_periods=n).mean()
    return out


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    rs = gain / loss.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    return out.where(loss != 0, 100.0).where(gain.notna())


def true_range(df: pd.DataFrame) -> pd.Series:
    prev = df["close"].shift(1)
    return pd.concat(
        [df["high"] - df["low"], (df["high"] - prev).abs(), (df["low"] - prev).abs()], axis=1
    ).max(axis=1)


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    return true_range(df).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def adx(df: pd.DataFrame, n: int = 14) -> pd.Series:
    up = df["high"].diff()
    down = -df["low"].diff()
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr = true_range(df).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    plus_di = 100 * pd.Series(plus_dm, index=df.index).ewm(alpha=1 / n, adjust=False, min_periods=n).mean() / tr
    minus_di = 100 * pd.Series(minus_dm, index=df.index).ewm(alpha=1 / n, adjust=False, min_periods=n).mean() / tr
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
    return dx.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Voegt alle indicatoren toe die de Chart Agent gebruikt."""
    d = df.copy()
    c = d["close"]
    d["ema20"] = ema(c, 20)
    d["ema50"] = ema(c, 50)
    d["ema200"] = ema(c, 200)
    d["rsi"] = rsi(c, 14)
    macd = ema(c, 12) - ema(c, 26)
    signal = macd.ewm(span=9, adjust=False, min_periods=9).mean()
    d["macd_hist"] = macd - signal
    d["atr"] = atr(d, 14)
    d["atr_pct"] = d["atr"] / c * 100
    d["adx"] = adx(d, 14)
    mid = c.rolling(20).mean()
    std = c.rolling(20).std()
    d["bb_pctb"] = (c - (mid - 2 * std)) / (4 * std).replace(0, np.nan)
    d["bb_mid"] = mid
    d["bb_width"] = 4 * std / mid.replace(0, np.nan) * 100          # bandbreedte in %
    # hoe hoog is de huidige volatiliteit t.o.v. de laatste 200 candles (0..1)
    d["atr_rank"] = d["atr_pct"].rolling(200, min_periods=50).rank(pct=True)
    d["vol_ratio"] = d["volume"] / d["volume"].rolling(20).mean().replace(0, np.nan)
    # Recente swing high/low (laatste 20 candles) voor stop-plaatsing
    d["swing_high"] = d["high"].rolling(20).max()
    d["swing_low"] = d["low"].rolling(20).min()
    return d

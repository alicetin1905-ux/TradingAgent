import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tradingagent.market import TF_MS  # noqa: E402

RULES = {"5m": "5min", "15m": "15min", "30m": "30min", "1h": "1h", "4h": "4h", "1d": "1D", "1w": "W-MON"}

START_MS = 1_700_006_400_000 - 1_700_006_400_000 % 604_800_000  # weekgrens


def make_history(days: int = 220, drift: float = 0.0, seed: int = 1, start_price: float = 50_000.0):
    """Synthetische 1m BTC-koers (random walk + drift), geresampled naar alle timeframes."""
    rng = np.random.default_rng(seed)
    n = days * 1440
    rets = rng.normal(drift, 0.0006, n)
    close = start_price * np.exp(np.cumsum(rets))
    open_ = np.concatenate([[start_price], close[:-1]])
    spread = np.abs(rng.normal(0, 0.0004, n)) * close
    high = np.maximum(open_, close) + spread
    low = np.minimum(open_, close) - spread
    vol = rng.uniform(50, 150, n)
    ts = START_MS + np.arange(n, dtype="int64") * 60_000
    m1 = pd.DataFrame({"ts": ts, "open": open_, "high": high, "low": low, "close": close, "volume": vol})
    m1.index = m1["ts"]
    data = {"1m": m1}
    dt = m1.set_index(pd.to_datetime(m1["ts"], unit="ms"))
    for tf, rule in RULES.items():
        label = "left"
        r = dt.resample(rule, label=label, closed=label).agg(
            {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
        r["ts"] = (r.index.astype("int64") // 1_000_000).astype("int64")
        r = r.set_index(r["ts"].values)
        data[tf] = r[["ts", "open", "high", "low", "close", "volume"]]
    return data


@pytest.fixture(scope="session")
def uptrend():
    return make_history(days=220, drift=0.00004, seed=7)


@pytest.fixture(scope="session")
def randomwalk():
    return make_history(days=220, drift=0.0, seed=3)

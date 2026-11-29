"""Backtest: speelt historische data af door exact dezelfde agents (paper broker).

Zo zie je vooraf hoe de Chart Agent, Execution Agent en Review Agent samen presteren
en hoe de Review Agent de parameters in de loop van de tijd bijstuurt.
"""
from __future__ import annotations

import copy
import logging
from pathlib import Path

import pandas as pd

from .config import Config, tzinfo_from
from .factory import build
from .market import HistoricalMarketData
from .storage import Storage
from .strategy_params import StrategyParams

log = logging.getLogger(__name__)


def run_backtest(cfg: Config, data: dict[str, pd.DataFrame], start_ms: int, end_ms: int,
                 step_minutes: int = 5, params: StrategyParams | None = None,
                 learn: bool = True, storage_path: str | None = None,
                 futures: dict[str, pd.DataFrame] | None = None) -> dict:
    cfg = copy.deepcopy(cfg)
    cfg.exchange.mode = "paper"
    market = HistoricalMarketData(data, futures if cfg.exchange.use_futures_data else None)
    if storage_path:
        Path(storage_path).unlink(missing_ok=True)
    storage = Storage(storage_path or ":memory:")
    params = copy.deepcopy(params) if params else StrategyParams()
    tmp_params = Path(cfg.data_dir) / "backtest_params.json"
    orch = build(cfg, market=market, storage=storage, params=params, use_llm=False, live_news=False)
    orch.review.params_path = tmp_params
    if not learn:
        orch.review.learning = False

    step = step_minutes * 60_000
    t = start_ms - start_ms % step + step
    days = set()
    while t <= end_ms:
        market.clock_ms = t
        orch.step(t)
        days.add(t // 86_400_000)
        t += step
    # open positie aan het eind sluiten tegen de laatste prijs
    for open_t in storage.open_trades():
        if open_t["status"] == "open":
            ex = orch.execution.broker.close(open_t, end_ms, "backtest_end")
            orch.execution._finalize(open_t, ex)

    if storage_path:   # eindtoestand wegschrijven zodat het dashboard de backtest kan tonen
        market.clock_ms = end_ms
        orch.publish_state(end_ms)
    trades = storage.closed_trades()
    stats = orch.review.stats()
    stats.update(
        start_balance=cfg.risk.capital_usd,
        end_balance=round(orch.execution.broker.balance(), 2),
        days=len(days),
        trades_per_day=round(len(trades) / max(1, len(days)), 2),
        max_drawdown_pct=_max_dd(cfg.risk.capital_usd, trades),
    )
    per_day = {}
    for tr in trades:
        d = pd.Timestamp(tr["entry_time"], unit="ms", tz="UTC").tz_convert(tzinfo_from(cfg.schedule.timezone)).date().isoformat()
        per_day[d] = per_day.get(d, 0) + 1
    return {"stats": stats, "trades": trades, "param_changes": storage.param_changes(),
            "reviews": storage.reviews(), "final_params": orch.chart.params.to_dict(),
            "trades_per_day": per_day}


def _max_dd(start: float, trades: list[dict]) -> float:
    eq, peak, dd = start, start, 0.0
    for t in trades:
        eq += t["pnl"]
        peak = max(peak, eq)
        dd = max(dd, (peak - eq) / peak * 100)
    return round(dd, 2)

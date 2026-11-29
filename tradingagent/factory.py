"""Bouwt het complete systeem (agents + broker + data) op basis van de config."""
from __future__ import annotations

from .agents.chart_agent import ChartAgent
from .agents.execution_agent import ExecutionAgent
from .agents.review_agent import ReviewAgent
from .brokers import CcxtBroker, PaperBroker
from .config import Config
from .llm import make_llm
from .market import LiveMarketData, MarketData, make_exchange
from .orchestrator import Orchestrator
from .storage import Storage
from .strategy_params import StrategyParams


def build(cfg: Config, market: MarketData | None = None, storage: Storage | None = None,
          params: StrategyParams | None = None, use_llm: bool = True, live_news: bool = True) -> Orchestrator:
    storage = storage or Storage(cfg.db_path)
    params = params or StrategyParams.load(cfg.params_path)
    exchange = None
    if market is None:
        exchange = make_exchange(cfg.exchange, authenticated=cfg.exchange.mode != "paper")
        market = LiveMarketData(exchange, cfg.exchange.symbol, cfg.exchange.candles_per_timeframe)
    if cfg.exchange.mode == "paper":
        broker = PaperBroker(market, storage, cfg.risk)
    else:
        broker = CcxtBroker(exchange or make_exchange(cfg.exchange, authenticated=True), cfg.exchange.symbol, cfg.risk)
    delay = cfg.schedule.review_delay_minutes * 60_000
    chart = ChartAgent(params)
    from .config import tzinfo_from

    execution = ExecutionAgent(cfg.risk, broker, storage, cfg.exchange.mode, delay,
                               tz=tzinfo_from(cfg.schedule.timezone))
    from .agents.counterfactual import Counterfactual

    review = ReviewAgent(params, cfg.params_path, market, storage, lookahead_ms=delay,
                         min_occurrences=cfg.review.min_occurrences, window=cfg.review.window,
                         learning=cfg.review.learning, llm=make_llm(cfg.llm) if use_llm else None,
                         counterfactual=Counterfactual(chart, market, cfg.risk), review_cfg=cfg.review)
    if cfg.outlook.enabled:
        chart.outlook_targets = review.outlook_targets = list(cfg.outlook.targets)
        chart.outlook_horizon = review.outlook_horizon = cfg.outlook.horizon_days
    orch = Orchestrator(cfg, market, storage, chart, execution, review)
    if live_news and cfg.news.enabled:
        from .news import NewsService

        orch.news = NewsService(cfg.news, storage, cfg.llm if use_llm else None)
        review.news = orch.news
    if live_news and cfg.macro.enabled:
        from .macro import MacroCalendar

        orch.macro = MacroCalendar(cfg.macro, storage)
    return orch

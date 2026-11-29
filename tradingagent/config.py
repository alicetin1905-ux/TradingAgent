"""Configuratie: laadt config.yaml (optioneel) bovenop veilige standaardwaarden.

API-sleutels komen NOOIT in config.yaml maar uit omgevingsvariabelen:
  EXCHANGE_API_KEY, EXCHANGE_API_SECRET, EXCHANGE_API_PASSWORD (OKX passphrase)
  ANTHROPIC_API_KEY (optioneel, voor de Claude-analyse in de Review Agent)
"""
from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

import yaml

TIMEFRAMES = ["1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"]


@dataclass
class ExchangeConfig:
    # Elke ccxt exchange-id met perpetual futures: okx, binanceusdm, bybit, bitget, ...
    id: str = "okx"
    symbol: str = "BTC/USDT:USDT"
    # "paper"  = gesimuleerde orders op live koersen (geen sleutels nodig)
    # "testnet" = echte orders op de demo/testnet omgeving van de exchange
    # "live"   = ECHT GELD
    mode: str = "paper"
    candles_per_timeframe: int = 300


@dataclass
class ScheduleConfig:
    loop_seconds: int = 60
    min_trades_per_day: int = 1
    max_trades_per_day: int = 3
    cooldown_minutes: int = 60          # minimale tijd tussen twee entries
    # Vanaf dit uur (UTC) zonder trade vandaag zakt de drempel naar de fallback-drempel
    force_after_hour_utc: int = 18
    # Laatste kans (UTC): nog soepelere drempel, maar nooit tegen de 4h/1d trend in
    last_call_hour_utc: int = 21
    review_delay_minutes: int = 240     # wacht na exit zodat de reviewer "wat gebeurde erna" kan zien


@dataclass
class RiskConfig:
    """Parameters van de Execution Agent. Deze past de Review Agent NIET aan."""
    # Kapitaal dat de Execution Agent mag gebruiken. Hij handelt met dit bedrag plus zijn eigen
    # gerealiseerde winst/verlies, ook als er meer op de exchange-rekening staat (live/testnet:
    # nooit meer dan de echte balans).
    capital_usd: float = 2_000.0
    # Risico per trade bij de start, in USDT (verlies als de SL geraakt wordt, incl. fees).
    # Dit schaalt mee met zijn equity: bij $2.000 -> $50 (2,5%), bij $2.400 -> $60, bij $1.800 -> $45.
    # Zet op 0 om in plaats daarvan risk_per_trade_pct te gebruiken.
    risk_per_trade_usd: float = 50.0
    # Alleen gebruikt als risk_per_trade_usd = 0: maximaal risico per trade (% van equity).
    risk_per_trade_pct: float = 1.0
    # Met adaptive_risk bepaalt de agent zelf hoeveel van dat maximum hij gebruikt:
    # minder na verliesreeksen en bij drawdown, nooit onder min_risk_per_trade_pct.
    min_risk_per_trade_pct: float = 0.5
    adaptive_risk: bool = True
    max_leverage: float = 5.0
    # Dagverlieslimiet in USDT: is het gerealiseerde verlies vandaag (incl. fees) zo groot,
    # dan geen nieuwe trades meer die dag. Een nieuwe trade riskeert nooit meer dan wat er
    # nog over is tot deze limiet. Zet op 0 om max_daily_loss_pct te gebruiken.
    max_daily_loss_usd: float = 150.0
    max_daily_loss_pct: float = 3.0      # alleen gebruikt als max_daily_loss_usd = 0
    max_drawdown_pct: float = 15.0       # kill switch vanaf piek-equity
    min_reward_risk: float = 1.2         # signalen met slechtere R:R worden geweigerd
    max_sl_distance_pct: float = 3.0     # SL verder dan dit % van entry -> weigeren
    min_sl_distance_pct: float = 0.15    # SL te dichtbij (ruis/fees) -> weigeren
    taker_fee_pct: float = 0.05
    slippage_pct: float = 0.02           # paper/backtest aanname
    max_hold_hours: float = 12.0         # positie sluiten na zoveel uur
    margin_mode: str = "isolated"


@dataclass
class LLMConfig:
    enabled: bool = False                # zet aan + ANTHROPIC_API_KEY voor tekstuele verliesanalyse
    model: str = "claude-opus-5-5"
    effort: str = "medium"


@dataclass
class Config:
    exchange: ExchangeConfig = field(default_factory=ExchangeConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    data_dir: str = "data"

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir) / "trading.db"

    @property
    def params_path(self) -> Path:
        return Path(self.data_dir) / "strategy_params.json"

    def to_dict(self) -> dict:
        return asdict(self)


def _merge(dc: Any, data: dict) -> None:
    valid = {f.name: f for f in fields(dc)}
    for key, value in (data or {}).items():
        if key not in valid:
            raise ValueError(f"Onbekende config-sleutel: {key}")
        current = getattr(dc, key)
        if is_dataclass(current):
            _merge(current, value)
        else:
            setattr(dc, key, type(current)(value) if current is not None else value)


def load_config(path: str | os.PathLike | None = None) -> Config:
    cfg = Config()
    p = Path(path) if path else Path("config.yaml")
    if p.exists():
        with open(p) as fh:
            _merge(cfg, yaml.safe_load(fh) or {})
    if cfg.exchange.mode not in ("paper", "testnet", "live"):
        raise ValueError("exchange.mode moet paper, testnet of live zijn")
    s = cfg.schedule
    if not 1 <= s.min_trades_per_day <= s.max_trades_per_day:
        raise ValueError("min_trades_per_day moet >= 1 en <= max_trades_per_day zijn")
    Path(cfg.data_dir).mkdir(parents=True, exist_ok=True)
    return cfg

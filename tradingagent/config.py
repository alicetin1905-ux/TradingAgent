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
    # Funding rate, open interest en long/short-verhouding meenemen in de analyse
    use_futures_data: bool = True
    # Geschatte liquidatieclusters gebruiken voor stop, entry en doel
    use_liquidity: bool = True


@dataclass
class ScheduleConfig:
    loop_seconds: int = 60
    min_trades_per_day: int = 1
    max_trades_per_day: int = 5
    cooldown_minutes: int = 60          # minimale tijd tussen twee entries
    # Vanaf dit uur (lokale tijd, zie timezone) zonder trade vandaag zakt de drempel naar de fallback-drempel
    # Tijdzone voor de handelsdag (quotum, daglimiet), de week (weeklimiet) en het dashboard.
    # IANA-naam (volgt zomer-/wintertijd) of een vaste afwijking zoals "+01:00" / "UTC+1".
    timezone: str = "Europe/Brussels"
    force_after_hour: int = 18
    # Laatste kans (lokale tijd): nog soepelere drempel, maar nooit tegen de 4h/1d trend in
    last_call_hour: int = 21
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
    taker_fee_pct: float = 0.05          # market-orders (stop-loss, noodsluiting)
    maker_fee_pct: float = 0.02          # limit-orders (entry, take-profits)
    slippage_pct: float = 0.02           # paper/backtest aanname, alleen bij market-orders
    # Entry als post-only limit-order (maker). Niet gevuld binnen de timeout -> geannuleerd.
    order_type: str = "limit"            # limit / market
    entry_timeout_minutes: int = 5
    # Gedeeltelijke winstname: bij +breakeven_at_r (Chart Agent-parameter) gaat deze fractie
    # eruit, de stop gaat naar break-even en de rest loopt met een meeschuivende stop.
    partial_tp_fraction: float = 0.5     # 0 = uit
    trail_r: float = 1.0                 # afstand van de meeschuivende stop, in R
    limit_reprices: int = 1              # directe limit-order niet gevuld: zo vaak opnieuw plaatsen
    max_weekly_loss_usd: float = 300.0   # weekverlieslimiet (maandag 00:00 UTC); 0 = uit
    outlook_against_factor: float = 0.75 # trade tegen je lange-termijnvisie in: 75% van het risico
    quality_sizing: bool = True          # positiegrootte naar signaalkwaliteit ...
    min_quality_factor: float = 0.6      # ... randgeval krijgt 60% van het risico
    funding_interval_hours: float = 8.0  # OKX: funding om 00:00, 08:00 en 16:00 UTC
    expensive_funding_pct: float = 0.03  # funding (per 8u) die als duur telt
    funding_avoid_minutes: int = 15      # geen entry zo kort voor een dure funding
    max_hold_hours: float = 24.0         # sluiten na zoveel uur als de eerste winstname niet gehaald is
    runner_max_hold_hours: float = 72.0  # harde limiet voor het restant na de eerste winstname
    margin_mode: str = "isolated"


def _default_feeds() -> dict[str, str]:
    return {
        "CoinDesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
        "Cointelegraph": "https://cointelegraph.com/rss",
        "Decrypt": "https://decrypt.co/feed",
        "The Block": "https://www.theblock.co/rss.xml",
        "Bitcoin Magazine": "https://bitcoinmagazine.com/feed",
    }


@dataclass
class NewsConfig:
    enabled: bool = True
    feeds: dict = field(default_factory=_default_feeds)
    refresh_minutes: int = 10
    lookback_hours: float = 6.0          # Chart Agent: nieuws van de laatste 6 uur telt mee
    use_claude: bool = True              # koppen laten labelen door Claude (als llm.enabled aan staat)


@dataclass
class MacroConfig:
    enabled: bool = True
    url: str = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
    countries: list = field(default_factory=lambda: ["USD"])
    impacts: list = field(default_factory=lambda: ["High"])
    before_minutes: int = 60          # geen nieuwe trades vanaf 60 min voor ...
    after_minutes: int = 60           # ... tot 60 min na een belangrijk event
    refresh_hours: float = 6.0


def _default_targets() -> list[dict]:
    return [
        {"date": "2027-02-18", "price": 75_000, "label": "18-02-2027"},
        {"date": "2028-04-15", "price": 125_000, "label": "april 2028"},
        {"date": "2029-08-15", "price": 180_000, "label": "Q3 2029"},
    ]


@dataclass
class OutlookConfig:
    """Lange-termijnvisie van de eigenaar: koersdoelen die de Review Agent in het achterhoofd houdt."""
    enabled: bool = True
    targets: list = field(default_factory=_default_targets)
    horizon_days: float = 90.0


@dataclass
class ReviewConfig:
    learning: bool = True        # false = Review Agent analyseert wel, maar past niets aan
    min_occurrences: int = 3     # diagnose moet zo vaak voorkomen ...
    window: int = 10             # ... in de laatste zoveel trades voordat er bijgestuurd wordt
    # Elke aanpassing eerst doorrekenen op de laatste trades; alleen doorvoeren als hij beter was
    test_changes: bool = True
    test_trades: int = 20
    test_min_trades: int = 5     # minder testbare trades: aanpassing gaat door zoals vroeger
    test_margin_r: float = 0.25  # nieuwe waarde moet minstens zoveel R beter zijn geweest
    # Segmenten (richting, sessie, regime, modus, verplicht) die structureel verliezen tijdelijk blokkeren
    # Exits afstemmen: elke N gesloten trades varianten van trailing stop, eerste winstname en
    # het niveau daarvan doorrekenen op de laatste trades; alleen de beste nemen als hij beter was
    exit_tune_every: int = 10
    segment_min_trades: int = 15
    segment_block_avg_r: float = -0.25
    segment_block_days: int = 14


@dataclass
class LLMConfig:
    enabled: bool = False                # zet aan + ANTHROPIC_API_KEY voor tekstuele verliesanalyse
    model: str = "claude-opus-5-5"
    effort: str = "medium"


@dataclass
class StrategyConfig:
    """Welke strategie de Chart Agent volgt.

    confluence : het oorspronkelijke systeem (8 timeframes, dagminimum) - standaard
    trend      : Donchian-55 (1H) + Supertrend/EMA 200 (4H), naast elkaar (zie README voor de backtest)
    """
    name: str = "confluence"
    donchian: bool = True
    supertrend: bool = True
    risk_pct: float = 0.5              # risico per trade (% van equity); vervangt risk_per_trade_usd bij trend
    max_drawdown_pct: float = 30.0     # kill switch bij trend (verliesreeksen van 20-30 trades zijn normaal)
    max_sl_distance_pct: float = 15.0  # Supertrend-stops liggen ruim (lijn + 1 ATR op de 4H)
    max_positions: int = 2             # één per setup; live voorlopig 1 (zie README)


@dataclass
class BackupConfig:
    """Dagelijkse kopie van trading.db en strategy_params.json (standaard naar iCloud Drive)."""
    enabled: bool = True
    dir: str = ""        # leeg = iCloud Drive/TradingAgent-backup, of data/backups als iCloud er niet is
    keep: int = 14       # zoveel dagen bewaren


@dataclass
class PagesConfig:
    """Dashboard live op GitHub Pages: de bot pusht elke paar minuten state.json naar een aparte branch.

    Let op: een publieke repo = iedereen met de link ziet saldo, trades en posities.
    """
    enabled: bool = False
    branch: str = "dashboard-data"       # alleen data, steeds 1 commit (wordt overschreven)
    interval_minutes: float = 2.0
    remote_url: str = ""                 # leeg = dezelfde remote als je TradingAgent-map (origin)


@dataclass
class Config:
    exchange: ExchangeConfig = field(default_factory=ExchangeConfig)
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    review: ReviewConfig = field(default_factory=ReviewConfig)
    news: NewsConfig = field(default_factory=NewsConfig)
    macro: MacroConfig = field(default_factory=MacroConfig)
    outlook: OutlookConfig = field(default_factory=OutlookConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    pages: PagesConfig = field(default_factory=PagesConfig)
    backup: BackupConfig = field(default_factory=BackupConfig)
    data_dir: str = "data"

    @property
    def db_path(self) -> Path:
        return Path(self.data_dir) / "trading.db"

    @property
    def params_path(self) -> Path:
        return Path(self.data_dir) / "strategy_params.json"

    def to_dict(self) -> dict:
        return asdict(self)


ASSET_NAMES = {"BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana"}


def base_asset(symbol: str) -> str:
    """'ETH/USDT:USDT' -> 'ETH'."""
    return symbol.split("/")[0].split("-")[0].upper()


def apply_strategy(cfg: "Config") -> "Config":
    """Trend-strategie: risicoregels die bij lange verliesreeksen en grote winnaars passen.
    - vast risico per trade (geen verkleining na verliezen: juist dan komen de grote trends)
    - geen positiegrootte naar 'signaalkwaliteit' (die hoort bij het confluence-systeem)
    - geen dagminimum, geen gedeeltelijke winstname, geen sluiten voor dure funding
    """
    import copy
    if cfg.strategy.name != "trend":
        return cfg
    cfg = copy.deepcopy(cfg)
    r, st = cfg.risk, cfg.strategy
    r.risk_per_trade_usd = 0.0
    r.risk_per_trade_pct = st.risk_pct
    r.min_risk_per_trade_pct = st.risk_pct
    r.adaptive_risk = False
    r.quality_sizing = False
    r.max_drawdown_pct = st.max_drawdown_pct
    r.max_sl_distance_pct = st.max_sl_distance_pct
    r.expensive_funding_pct = 0.0
    r.min_reward_risk = 1.2
    cfg.schedule.min_trades_per_day = 0
    return cfg


_RENAMED = {"force_after_hour_utc": "force_after_hour", "last_call_hour_utc": "last_call_hour"}


def tzinfo_from(name: str):
    """'Europe/Brussels' (zomer-/wintertijd), '+01:00', 'UTC+1' of 'UTC'."""
    import re
    from datetime import timedelta, timezone as _tz
    n = (name or "UTC").strip()
    m = re.fullmatch(r"(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?", n, re.I)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        return _tz(sign * timedelta(hours=int(m.group(2)), minutes=int(m.group(3) or 0)), n)
    if n.upper() in ("UTC", "GMT", "Z"):
        return _tz.utc
    from zoneinfo import ZoneInfo
    return ZoneInfo(n)


def _merge(dc: Any, data: dict) -> None:
    data = {_RENAMED.get(k, k): v for k, v in (data or {}).items()}   # oude sleutelnamen blijven werken
    valid = {f.name: f for f in fields(dc)}
    for key, value in (data or {}).items():
        if key not in valid:
            raise ValueError(f"Onbekende config-sleutel: {key}")
        current = getattr(dc, key)
        if is_dataclass(current):
            _merge(current, value)
        else:
            setattr(dc, key, value if isinstance(current, (dict, list)) else (type(current)(value) if current is not None else value))


def load_config(path: str | os.PathLike | None = None) -> Config:
    cfg = Config()
    p = Path(path) if path else Path("config.yaml")
    if p.exists():
        with open(p) as fh:
            _merge(cfg, yaml.safe_load(fh) or {})
    if cfg.exchange.mode not in ("paper", "testnet", "live"):
        raise ValueError("exchange.mode moet paper, testnet of live zijn")
    tzinfo_from(cfg.schedule.timezone)          # ongeldige tijdzone -> meteen een duidelijke fout
    if cfg.risk.order_type not in ("limit", "market"):
        raise ValueError("risk.order_type moet limit of market zijn")
    if not 0 <= cfg.risk.partial_tp_fraction < 1:
        raise ValueError("risk.partial_tp_fraction moet tussen 0 en 1 liggen")
    s = cfg.schedule
    if not 0 <= s.min_trades_per_day <= s.max_trades_per_day:
        raise ValueError("min_trades_per_day moet >= 0 en <= max_trades_per_day zijn")
    if cfg.strategy.name not in ("trend", "confluence"):
        raise ValueError("strategy.name moet trend of confluence zijn")
    Path(cfg.data_dir).mkdir(parents=True, exist_ok=True)
    return cfg

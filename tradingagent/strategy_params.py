"""Instelbare parameters van de Chart Agent.

De Review Agent mag ALLEEN deze parameters aanpassen, altijd binnen vaste grenzen
(BOUNDS), in kleine stapjes, en elke wijziging wordt met reden gelogd.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import TIMEFRAMES

DEFAULT_TF_WEIGHTS = {
    "1m": 0.06, "5m": 0.08, "15m": 0.11, "30m": 0.12,
    "1h": 0.18, "4h": 0.20, "1d": 0.15, "1w": 0.10,
}

# (min, max) per scalaire parameter
BOUNDS: dict[str, tuple[float, float]] = {
    "entry_threshold": (0.20, 0.70),
    "fallback_threshold": (0.10, 0.50),
    "min_agreement": (0.45, 0.85),
    "w_trend": (0.10, 0.70),
    "w_momentum": (0.10, 0.70),
    "w_meanrev": (0.00, 0.50),
    "sl_atr_mult": (1.0, 4.0),
    "reward_risk": (1.2, 4.0),
    "breakeven_at_r": (0.6, 3.0),
    "max_entry_atr_pct_5m": (0.15, 1.5),
    "min_adx_1h": (0.0, 30.0),
    "overextended_rsi": (65.0, 85.0),
    "w_futures": (0.0, 0.40),
    "funding_extreme": (0.0001, 0.0010),
    "w_news": (0.0, 0.30),
    "trend_adx": (15.0, 35.0),
    "range_adx": (10.0, 25.0),
    "chaos_atr_pctile": (0.80, 0.995),
    "range_band": (0.70, 1.05),
    "pullback_atr": (0.0, 1.0),
    "pullback_max_atr": (0.3, 2.0),
    "level_min_r": (0.5, 2.0),
    "liq_strong": (0.05, 0.40),
    "liq_sweep_atr": (0.5, 3.0),
    "trail_r": (0.5, 2.5),
    "partial_fraction": (0.2, 0.8),
}
TF_WEIGHT_BOUNDS = (0.02, 0.40)


def _bounded_normalize(weights: dict[str, float], lo: float, hi: float) -> dict[str, float]:
    """Normaliseert gewichten naar som 1 met elk gewicht binnen [lo, hi].

    Eerst schalen naar som 1, daarna een verschuiving t zoeken (bisectie) zodat
    sum(clip(w + t, lo, hi)) == 1. Vereist n*lo <= 1 <= n*hi.
    """
    keys = list(weights)
    total = sum(max(0.0, float(v)) for v in weights.values())
    w = [max(0.0, float(weights[k])) / total if total > 0 else 1 / len(keys) for k in keys]

    def mass(t: float) -> float:
        return sum(min(hi, max(lo, x + t)) for x in w)

    a, b = -1.0, 1.0
    for _ in range(60):
        mid = (a + b) / 2
        if mass(mid) < 1.0:
            a = mid
        else:
            b = mid
    return {k: round(min(hi, max(lo, x + b)), 4) for k, x in zip(keys, w)}


@dataclass
class StrategyParams:
    tf_weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_TF_WEIGHTS))
    entry_threshold: float = 0.35       # |confluence| nodig voor een normale trade
    fallback_threshold: float = 0.20    # gebruikt als de dag-minimum nog niet gehaald is
    min_agreement: float = 0.55         # gewogen fractie timeframes die de richting delen
    w_trend: float = 0.45               # gewicht trend-component per timeframe
    w_momentum: float = 0.35            # gewicht momentum-component
    w_meanrev: float = 0.20             # gewicht mean-reversion (RSI/Bollinger extremen)
    require_htf_alignment: bool = True  # niet tegen de 4h+1d trend in traden
    sl_atr_mult: float = 1.8            # SL afstand = mult * ATR(15m), minstens voorbij swing
    reward_risk: float = 2.0            # TP = entry +/- reward_risk * risico
    breakeven_at_r: float = 1.0         # bij +X R: eerste winstname, SL naar break-even, daarna trailing
    partial_fraction: float = 0.5       # deel van de positie bij de eerste winstname (leerbaar)
    trail_r: float = 1.0                # afstand meeschuivende stop na de eerste winstname, in R (leerbaar)
    max_entry_atr_pct_5m: float = 0.60  # niet instappen als ATR(5m) in % hoger is (chaos)
    min_adx_1h: float = 12.0            # minimale trendsterkte op 1h
    overextended_rsi: float = 75.0      # RSI(15m/1h) voorbij dit niveau in trade-richting = te laat
    w_futures: float = 0.05             # aandeel van funding/OI/long-short in de confluence (start klein)
    funding_extreme: float = 0.0003     # funding (per 8u) die als 'overvol' telt (0,03%)
    w_news: float = 0.05                # aandeel van het nieuws-sentiment in de confluence (start klein)
    # marktregime
    trend_adx: float = 22.0             # ADX(1h) vanaf hier = trend
    range_adx: float = 18.0             # ADX(1h) onder dit = zijwaarts
    chaos_atr_pctile: float = 0.95      # volatiliteit (1h) in de hoogste 5% van 200 uur = chaos
    range_enabled: bool = True          # in een zijwaartse markt terug naar het midden handelen
    range_band: float = 0.90            # %B(15m) >= dit = bovenkant band (<= 1-dit = onderkant)
    # instappen op een terugval
    pullback_enabled: bool = True
    pullback_atr: float = 0.3           # ver voorbij EMA20: wacht op een terugval van 0,3 x ATR(15m)
    pullback_max_atr: float = 1.0       # binnen 1 ATR van EMA20(15m): limit net bij de EMA
    pullback_timeout_minutes: int = 30  # zo lang mag een terugval-order wachten
    # prijsniveaus
    use_levels: bool = True
    level_min_r: float = 0.5            # dag-/weekniveau binnen 0,5R voor de entry = geen trade; verder = doel ervoor
    # geschatte liquidatieclusters
    use_liquidity: bool = True
    liq_strong: float = 0.15            # cluster met >= 15% van alle liquidaties binnen +-8% = groot
    liq_sweep_atr: float = 1.5          # groot cluster binnen 1,5 ATR tegen de richting -> sweep-entry
    # momentum-uitbraak: snelle beweging op 5m-1h + net gebroken niveau, ook als 1D/1W ertegen staan
    momentum_enabled: bool = False
    mom_min_score: float = 0.30         # gemiddelde score 5m/15m/30m/1h minstens zo sterk (en alle 4 dezelfde kant)
    mom_max_4h_against: float = 0.35    # 4h mag hooguit zo sterk tegen de richting in staan
    mom_max_rsi: float = 80.0           # RSI(15m) niet extremer dan dit
    mom_min_vol: float = 1.1            # volume(15m) minstens 1,1x het gemiddelde
    mom_break_atr: float = 1.0          # niveau gebroken binnen 1 ATR(1h) achter de prijs
    mom_sl_atr: float = 1.2             # stop zonder niveau: 1,2 x ATR(15m)
    mom_rr: float = 2.0                 # doel = 2R
    mom_risk_factor: float = 0.5        # halve positie (lagere zekerheid dan een trend-trade)
    # door de Review Agent tijdelijk geblokkeerde segmenten {segment: tot-timestamp-ms}
    blocked_segments: dict = field(default_factory=dict)
    version: int = 1

    # ------------------------------------------------------------------ io
    @classmethod
    def load(cls, path: Path) -> "StrategyParams":
        if path.exists():
            data = json.loads(path.read_text())
            p = cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
            for tf in TIMEFRAMES:
                p.tf_weights.setdefault(tf, DEFAULT_TF_WEIGHTS[tf])
            return p.clamp()
        p = cls()
        p.save(path)
        return p

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2))
        tmp.replace(path)

    def to_dict(self) -> dict:
        return asdict(self)

    # ------------------------------------------------------------ helpers
    def clamp(self) -> "StrategyParams":
        for name, (lo, hi) in BOUNDS.items():
            setattr(self, name, float(min(hi, max(lo, getattr(self, name)))))
        if self.fallback_threshold > self.entry_threshold:
            self.fallback_threshold = self.entry_threshold
        self.tf_weights = _bounded_normalize(self.tf_weights, *TF_WEIGHT_BOUNDS)
        return self

    def adjust(self, name: str, delta: float) -> tuple[float, float]:
        """Verschuift een parameter met delta binnen de grenzen. Geeft (oud, nieuw)."""
        old = getattr(self, name)
        lo, hi = BOUNDS[name]
        new = float(min(hi, max(lo, old + delta)))
        setattr(self, name, round(new, 4))
        return old, getattr(self, name)

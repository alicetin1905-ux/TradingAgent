"""Macro-kalender: geen nieuwe trades rond groot economisch nieuws (FOMC, CPI, banencijfers...).

Bron: de gratis weekkalender van Forex Factory (JSON, geen sleutel). Alleen live; voor
backtests is geen historische kalender beschikbaar. Lukt ophalen niet, dan blokkeert de
kalender niets (de bot blijft gewoon werken) en wordt dat gelogd.
"""
from __future__ import annotations

import json
import logging
import ssl
import os
import urllib.request
from datetime import datetime

from .config import MacroConfig

log = logging.getLogger(__name__)


def _ctx() -> ssl.SSLContext:
    ca = os.getenv("CCXT_CA_BUNDLE") or os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("SSL_CERT_FILE")
    return ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()


def parse_events(raw: bytes, countries: list[str], impacts: list[str]) -> list[dict]:
    out = []
    for e in json.loads(raw):
        if e.get("country") not in countries or e.get("impact") not in impacts:
            continue
        try:
            ts = int(datetime.fromisoformat(e["date"]).timestamp() * 1000)
        except (KeyError, ValueError, TypeError):
            continue
        out.append({"ts": ts, "title": str(e.get("title", ""))[:120], "country": e.get("country"),
                    "impact": e.get("impact")})
    return sorted(out, key=lambda x: x["ts"])


def _rel(minutes: float) -> str:
    m = int(round(abs(minutes)))
    return f"over {m} min" if minutes > 0 else f"{m} min geleden"


class MacroCalendar:
    RETRY_MS = 30 * 60_000      # na een mislukte poging over 30 min opnieuw (niet pas na 6 uur)

    def __init__(self, cfg: MacroConfig, storage=None):
        self.cfg = cfg
        self.storage = storage
        self.events: list[dict] = []
        self._last = 0
        cached = storage.get_kv("macro_events") if storage is not None else None
        if cached:     # na een herstart de laatst opgehaalde kalender hergebruiken
            self.events, self._last = cached.get("events", []), int(cached.get("fetched", 0))

    def refresh(self, now_ms: int) -> None:
        if now_ms - self._last < self.cfg.refresh_hours * 3_600_000:
            return
        try:
            req = urllib.request.Request(self.cfg.url, headers={"User-Agent": "Mozilla/5.0 (compatible; TradingAgent/1.0)"})
            with urllib.request.urlopen(req, timeout=15, context=_ctx()) as r:
                self.events = parse_events(r.read(2_000_000), self.cfg.countries, self.cfg.impacts)
            self._last = now_ms
            if self.storage is not None:
                self.storage.set_kv("macro_events", {"fetched": now_ms, "events": self.events})
            log.info("Macro-kalender: %d belangrijke events deze week", len(self.events))
        except Exception as e:
            # eerder opgehaalde events blijven gelden; over 30 min opnieuw proberen
            self._last = now_ms - int(self.cfg.refresh_hours * 3_600_000) + self.RETRY_MS
            log.warning("macro-kalender niet beschikbaar (%s) - %d bekende events blijven gelden, "
                        "nieuwe poging over 30 min", e, len(self.events))

    def blackout(self, now_ms: int) -> dict | None:
        for e in self.events:
            dt_min = (e["ts"] - now_ms) / 60_000
            if -self.cfg.after_minutes <= dt_min <= self.cfg.before_minutes:
                return {**e, "when": _rel(dt_min)}
        return None

    def upcoming(self, now_ms: int, n: int = 4) -> list[dict]:
        return [{**e, "when": _rel((e["ts"] - now_ms) / 60_000)} for e in self.events
                if e["ts"] >= now_ms - self.cfg.after_minutes * 60_000][:n]

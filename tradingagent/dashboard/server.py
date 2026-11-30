"""Live dashboard voor de drie agents.

  python -m tradingagent dashboard            # http://localhost:8050
  python -m tradingagent dashboard --db data/backtest.db

Leest alleen uit de database (de draaiende bot schrijft elke minuut de status weg).
Er is geen schrijftoegang en de server luistert standaard alleen op localhost.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ..config import Config, tzinfo_from
from ..report import weekly_report

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
# bestanden voor "Voeg toe aan Dock" / beginscherm (web-app)
STATIC_FILES = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/icon-192.png": ("icon-192.png", "image/png"),
    "/icon-512.png": ("icon-512.png", "image/png"),
    "/icon-maskable-512.png": ("icon-maskable-512.png", "image/png"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "/apple-touch-icon-precomposed.png": ("apple-touch-icon.png", "image/png"),
    "/favicon.ico": ("icon-192.png", "image/png"),
    "/chart": ("chart.html", "text/html; charset=utf-8"),
    "/chart.html": ("chart.html", "text/html; charset=utf-8"),
    "/vendor/lightweight-charts.js": ("vendor/lightweight-charts.js", "application/javascript"),
    "/vendor/LICENSE-lightweight-charts.txt": ("vendor/LICENSE-lightweight-charts.txt", "text/plain; charset=utf-8"),
}


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _kv(conn: sqlite3.Connection, key: str, default=None):
    r = conn.execute("SELECT v FROM kv WHERE k = ?", (key,)).fetchone()
    return json.loads(r["v"]) if r else default


def _scalar(conn: sqlite3.Connection, sql: str):
    r = conn.execute(sql).fetchone()
    return r[0] if r else None


def build_state(cfg: Config, db_path: Path) -> dict:
    from ..config import apply_strategy
    cfg = apply_strategy(cfg)          # toon de regels die de bot echt gebruikt (bv. geen dagminimum bij trend)
    if not db_path.exists():
        return {"error": f"database {db_path} bestaat nog niet - start eerst de bot"}
    conn = _connect(db_path)
    try:
        closed = [dict(r) for r in conn.execute(
            "SELECT id, side, entry_time, entry_price, exit_time, exit_price, exit_reason, pnl, pnl_r, "
            "signal_id, partial_done, fees FROM trades WHERE status = 'closed' ORDER BY id").fetchall()]
        equity, curve = cfg.risk.capital_usd, [[None, cfg.risk.capital_usd]]
        for t in closed:
            equity += t["pnl"] or 0
            curve.append([t["exit_time"], round(equity, 2)])
        wins = [t for t in closed if (t["pnl"] or 0) > 0]
        gross_win = sum(t["pnl"] for t in wins)
        gross_loss = -sum(t["pnl"] for t in closed if (t["pnl"] or 0) <= 0)
        stats = {
            "trades": len(closed),
            "fees": round(sum(t["fees"] or 0 for t in closed), 2),
            "cancelled": _scalar(conn, "SELECT COUNT(*) FROM trades WHERE status = 'cancelled'"),
            "winrate": round(len(wins) / len(closed), 3) if closed else None,
            "total_pnl": round(sum(t["pnl"] or 0 for t in closed), 2),
            "avg_r": round(sum(t["pnl_r"] or 0 for t in closed) / len(closed), 3) if closed else None,
            "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        }
        reviews = []
        for r in conn.execute("SELECT r.*, t.side, t.pnl, t.pnl_r, t.exit_reason FROM reviews r "
                              "LEFT JOIN trades t ON t.id = r.trade_id ORDER BY r.id DESC LIMIT 12"):
            d = dict(r)
            d["diagnoses"] = [{"code": x["code"], "uitleg": x["uitleg"], "count": x.get("count"),
                               "needed": x.get("needed"), "status": x.get("status"), "test": x.get("test")}
                              for x in json.loads(d["diagnoses"] or "[]")]
            d["adjustments"] = [a for a in json.loads(d["adjustments"] or "[]")
                                if a.get("reason") not in ("decay_naar_standaard", "tf_accuracy")]
            nw = d.pop("news", None)
            d["news"] = json.loads(nw) if nw else None
            llm = d.pop("llm_analysis", None)
            d["claude"] = json.loads(llm).get("samenvatting") if llm else None
            reviews.append(d)
        changes = [dict(r) for r in conn.execute(
            "SELECT * FROM param_changes WHERE reason NOT IN ('decay_naar_standaard', 'tf_accuracy', 'futures_accuracy', "
            "'nieuws_nauwkeurigheid') "
            "ORDER BY id DESC LIMIT 25")]
        now = int(time.time() * 1000)
        week_changes = [dict(r) for r in conn.execute(
            "SELECT ts, trade_id, param, old, new, reason FROM param_changes WHERE ts >= ? ORDER BY ts",
            (now - 15 * 86_400_000,))]
        weekly = weekly_report(closed, week_changes, tzinfo_from(cfg.schedule.timezone), now)
        signals = [dict(r) for r in conn.execute(
            "SELECT id, ts, direction, confluence, forced, action, reason FROM signals ORDER BY id DESC LIMIT 10")]
        news = []
        try:
            news = [dict(r) for r in conn.execute(
                "SELECT ts, source, title, url, label, score, method FROM news ORDER BY ts DESC LIMIT 25")]
        except sqlite3.OperationalError:   # oude database zonder nieuws-tabel
            pass
        events = {
            "signal": _scalar(conn, "SELECT MAX(ts) FROM signals"),
            "open": _scalar(conn, "SELECT MAX(entry_time) FROM trades"),
            "close": _scalar(conn, "SELECT MAX(exit_time) FROM trades WHERE status = 'closed'"),
            "review": _scalar(conn, "SELECT MAX(ts) FROM reviews"),
            "adjust": _scalar(conn, "SELECT MAX(ts) FROM param_changes"),
            "counts": {
                "signals": _scalar(conn, "SELECT COUNT(*) FROM signals"),
                "trades": _scalar(conn, "SELECT COUNT(*) FROM trades"),
                "closed": len(closed),
                "reviews": _scalar(conn, "SELECT COUNT(*) FROM reviews"),
                "changes": _scalar(conn, "SELECT COUNT(*) FROM param_changes"),
            },
        }
        return {
            "server_time": int(time.time() * 1000),
            "meta": {"exchange": cfg.exchange.id, "symbol": cfg.exchange.symbol, "mode": cfg.exchange.mode,
                     "heartbeat": _kv(conn, "heartbeat"),
                     "schedule": {"min": cfg.schedule.min_trades_per_day, "max": cfg.schedule.max_trades_per_day,
                                  "force_hour": cfg.schedule.force_after_hour,
                                  "last_call_hour": cfg.schedule.last_call_hour},
                     "timezone": cfg.schedule.timezone},
            "chart": _kv(conn, "chart_state"),
            "execution": _kv(conn, "execution_state"),
            "quota": _kv(conn, "quota_state"),
            "segments": _kv(conn, "segments", {}),
            "exit_tuning": _kv(conn, "exit_tuning"),
            "review": {"stats": stats, "reviews": reviews, "changes": changes, "weekly": weekly},
            "trades": closed[-40:][::-1],
            "signals": signals,
            "equity_curve": curve[-200:],
            "news": news,
            "events": events,
        }
    finally:
        conn.close()


def make_handler(cfg: Config, db_path: Path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # stil
            log.debug(fmt, *args)

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            elif path in STATIC_FILES:
                fname, ctype = STATIC_FILES[path]
                self._send(200, (STATIC / fname).read_bytes(), ctype)
            elif path == "/api/state":
                try:
                    body = json.dumps(build_state(cfg, db_path), default=str).encode()
                    self._send(200, body, "application/json")
                except Exception as e:  # database bezet / corrupt
                    log.exception("state")
                    self._send(500, json.dumps({"error": str(e)}).encode(), "application/json")
            else:
                self._send(404, b"not found", "text/plain")

    return Handler


def serve(cfg: Config, db_path: Path | None = None, host: str = "127.0.0.1", port: int = 8050) -> None:
    db_path = Path(db_path or cfg.db_path)
    httpd = ThreadingHTTPServer((host, port), make_handler(cfg, db_path))
    print(f"Dashboard: http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}  (database: {db_path})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()

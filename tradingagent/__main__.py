"""CLI.

  python -m tradingagent analyze              eenmalige multi-timeframe analyse
  python -m tradingagent run                  de agents continu laten draaien
  python -m tradingagent backtest --days 30   historische test met dezelfde agents
  python -m tradingagent report               resultaten, reviews en parameterwijzigingen
  python -m tradingagent dashboard            live dashboard op http://localhost:8050
  python -m tradingagent pages-publish        dashboard 1x naar GitHub Pages (eerste keer inloggen)
  python -m tradingagent reset-killswitch     kill switch na max drawdown handmatig vrijgeven
"""
from __future__ import annotations

import argparse
from pathlib import Path
import json
import logging
import signal
import sys
import time

from .config import load_config


def _setup_logging(verbose: bool, logfile: str | None = None) -> None:
    handlers = [logging.StreamHandler(sys.stdout)]
    if logfile:
        handlers.append(logging.FileHandler(logfile))
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", handlers=handlers)
    logging.getLogger("ccxt").setLevel(logging.WARNING)


def cmd_analyze(cfg, args):
    from .agents.chart_agent import ChartAgent
    from .market import LiveMarketData, make_exchange
    from .strategy_params import StrategyParams

    md = LiveMarketData(make_exchange(cfg.exchange), cfg.exchange.symbol, cfg.exchange.candles_per_timeframe)
    now = md.now_ms()
    agent = ChartAgent(StrategyParams.load(cfg.params_path))
    sig = agent.analyze(md.frames(now), now, md.last_price(now))
    print(f"\n{'TF':>4} {'score':>7} {'trend':>6} {'mom':>6} {'mrev':>6} {'RSI':>6} {'ADX':>6} {'ATR%':>6}")
    for tf, s in sig.snapshot.get("timeframes", {}).items():
        print(f"{tf:>4} {s['score']:>+7.3f} {s['trend']:>+6.2f} {s['momentum']:>+6.2f} {s['meanrev']:>+6.2f} "
              f"{s['rsi'] or 0:>6.1f} {s['adx'] or 0:>6.1f} {s['atr_pct'] or 0:>6.3f}")
    print(f"\nConfluence {sig.confluence:+.3f}  agreement {sig.agreement:.2f}  -> {sig.direction.upper()}")
    if sig.actionable:
        print(f"Entry {sig.entry}  SL {sig.stop_loss}  TP {sig.take_profit}")
    print("Redenen:", "; ".join(sig.reasons))


def cmd_run(cfg, args):
    from .factory import build

    log = logging.getLogger("run")
    if cfg.exchange.mode == "live" and not args.i_understand_live_risk:
        sys.exit("LIVE modus handelt met echt geld. Start opnieuw met --i-understand-live-risk "
                 "als je dat echt wilt (test eerst met mode: paper en testnet).")
    orch = build(cfg)
    orch.publish = True
    try:   # na een herstart eerst controleren wat er echt bij de exchange openstaat
        for note in orch.execution.reconcile(orch.market.now_ms()):
            log.warning("Reconciliatie: %s", note)
    except Exception:
        log.exception("Reconciliatie mislukt - controleer de positie handmatig op de exchange")
    if args.dashboard:
        import threading

        from .dashboard.server import serve
        threading.Thread(target=serve, args=(cfg, cfg.db_path, args.host, args.port), daemon=True).start()
    from .backup import BackupService
    backups = BackupService(cfg)
    publisher = None
    if cfg.pages.enabled:
        from .dashboard.pages import PagesPublisher
        publisher = PagesPublisher(cfg)
        log.info("GitHub Pages: status wordt elke %.0f min gepubliceerd naar branch %s",
                 cfg.pages.interval_minutes, cfg.pages.branch)
    log.info("Gestart: exchange=%s symbol=%s mode=%s", cfg.exchange.id, cfg.exchange.symbol, cfg.exchange.mode)
    stop = {"flag": False}
    signal.signal(signal.SIGINT, lambda *_: stop.update(flag=True))
    signal.signal(signal.SIGTERM, lambda *_: stop.update(flag=True))
    while not stop["flag"]:
        started = time.time()
        try:
            orch.step(orch.market.now_ms())
        except Exception:
            log.exception("Fout in stap - volgende poging bij de volgende cyclus")
        if publisher:
            publisher.maybe_publish()
        backups.maybe_run()
        time.sleep(max(1.0, cfg.schedule.loop_seconds - (time.time() - started)))
    log.info("Gestopt. Let op: een open positie blijft op de exchange staan met SL/TP.")


def cmd_backtest(cfg, args):
    from .backtest import run_backtest
    from .market import download_history, fetch_futures_history, make_exchange

    end = int(time.time() * 1000) - 60_000
    end -= end % 60_000
    start = end - args.days * 86_400_000
    logging.getLogger("tradingagent").setLevel(logging.WARNING)
    print(f"Historie downloaden ({args.days} dagen, alle 8 timeframes)...")
    if args.source == "binance":   # openbare Binance-datadump: jaren historie incl. open interest/long-short
        from .binance_data import binance_symbol, download_history_binance, fetch_futures_history_binance
        cache = Path(cfg.data_dir) / "binance"
        bsym = binance_symbol(cfg.exchange.symbol)
        data = download_history_binance(start, end, cache, bsym)
        from .binance_data import last_complete_ms
        end = min(end, last_complete_ms(data))
        fut = fetch_futures_history_binance(start - 7 * 86_400_000, end, cache, bsym) if cfg.exchange.use_futures_data else None
    else:
        ex = make_exchange(cfg.exchange)
        data = download_history(ex, cfg.exchange.symbol, start, end)
        fut = fetch_futures_history(ex, cfg.exchange.symbol, start - 7 * 86_400_000, end) \
            if cfg.exchange.use_futures_data else None
    print("Backtest draaien...")
    res = run_backtest(cfg, data, start, end, step_minutes=args.step, learn=not args.no_learn,
                       storage_path=args.save, futures=fut)
    print(json.dumps(res["stats"], indent=2))
    print("\nTrades per dag:", res["trades_per_day"])
    for t in res["trades"]:
        print(f"#{t['id']:>3} {t['side']:<5} entry {t['entry_price']:.1f} exit {t['exit_price']:.1f} "
              f"{t['exit_reason']:<13} {t['pnl']:>9.2f} ({t['pnl_r']:+.2f}R)")
    print(f"\nParameterwijzigingen door Review Agent: {len(res['param_changes'])}")
    for c in res["param_changes"][-25:]:
        print(f"  trade #{c['trade_id']}: {c['param']} {c['old']} -> {c['new']} ({c['reason']})")


def cmd_dashboard(cfg, args):
    from .dashboard.server import serve

    serve(cfg, args.db or cfg.db_path, args.host, args.port)


def cmd_pages_publish(cfg, args):
    """Eenmalig publiceren in de terminal (git mag hier om je GitHub-inlog vragen)."""
    from .dashboard.pages import PagesPublisher, pages_url

    pub = PagesPublisher(cfg)
    remote = pub.remote_url()
    print(f"Publiceren naar {remote} (branch {cfg.pages.branch})...")
    print("Vraagt git om een gebruikersnaam en wachtwoord? Gebruikersnaam = je GitHub-naam, "
          "wachtwoord = je fine-grained token (zie README). De Mac onthoudt het daarna.")
    pub.publish(interactive=True)
    print("Gelukt.", f"Dashboard: {pages_url(remote)}" if pages_url(remote) else "")
    if not cfg.pages.enabled:
        print("Let op: zet in config.yaml 'pages: enabled: true' zodat de bot dit elke paar minuten doet.")


def cmd_backup(cfg, args):
    from .backup import backup_dir, make_backup

    print(f"Back-up naar {backup_dir(cfg)} ...")
    print("Gelukt:", make_backup(cfg))


def cmd_report(cfg, args):
    from .agents.review_agent import ReviewAgent
    from .storage import Storage
    from .strategy_params import StrategyParams

    st = Storage(cfg.db_path)
    ra = ReviewAgent(StrategyParams.load(cfg.params_path), cfg.params_path, None, st, 0)
    print(json.dumps(ra.stats(), indent=2))
    print("\nLaatste reviews:")
    for r in st.reviews()[-10:]:
        diags = ", ".join(d["code"] for d in json.loads(r["diagnoses"] or "[]")) or "-"
        print(f"  trade #{r['trade_id']} {r['outcome']:<4} MFE {r['mfe_r']}R MAE {r['mae_r']}R: {diags}")
        if r["llm_analysis"]:
            print("    Claude:", json.loads(r["llm_analysis"]).get("samenvatting"))
    print("\nLaatste parameterwijzigingen:")
    for c in st.param_changes()[-15:]:
        print(f"  trade #{c['trade_id']}: {c['param']} {c['old']} -> {c['new']} ({c['reason']})")
    print(f"\nKill switch: {'AAN' if st.get_kv('halted') else 'uit'}")


def cmd_reset(cfg, args):
    from .storage import Storage

    st = Storage(cfg.db_path)
    st.set_kv("halted", False)
    st.set_kv("peak_equity", None)
    print("Kill switch gereset.")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="tradingagent")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("analyze")
    r = sub.add_parser("run")
    r.add_argument("--i-understand-live-risk", action="store_true")
    r.add_argument("--logfile", default=None)
    r.add_argument("--dashboard", action="store_true", help="start ook het dashboard")
    r.add_argument("--host", default="127.0.0.1")
    r.add_argument("--port", type=int, default=8050)
    b = sub.add_parser("backtest")
    b.add_argument("--days", type=int, default=14)
    b.add_argument("--step", type=int, default=5, help="minuten tussen beslismomenten")
    b.add_argument("--no-learn", action="store_true", help="Review Agent past niets aan")
    b.add_argument("--source", choices=["okx", "binance"], default="okx",
                   help="binance = gratis datadump (data.binance.vision), geschikt voor jaren historie")
    b.add_argument("--save", default=None, help="sla de backtest op in deze database (voor het dashboard)")
    d = sub.add_parser("dashboard")
    d.add_argument("--db", default=None, help="andere database, bijv. data/backtest.db")
    d.add_argument("--host", default="127.0.0.1", help="0.0.0.0 = ook bereikbaar vanaf je telefoon in je netwerk")
    d.add_argument("--port", type=int, default=8050)
    sub.add_parser("report")
    sub.add_parser("reset-killswitch")
    sub.add_parser("backup", help="nu een back-up maken van de database en parameters")
    sub.add_parser("pages-publish", help="dashboard-status 1x naar GitHub Pages pushen (eerste keer: inloggen)")
    args = ap.parse_args(argv)
    _setup_logging(args.verbose, getattr(args, "logfile", None))
    cfg = load_config(args.config)
    {"analyze": cmd_analyze, "run": cmd_run, "backtest": cmd_backtest,
     "report": cmd_report, "reset-killswitch": cmd_reset, "dashboard": cmd_dashboard,
     "pages-publish": cmd_pages_publish, "backup": cmd_backup}[args.cmd](cfg, args)


if __name__ == "__main__":
    main()

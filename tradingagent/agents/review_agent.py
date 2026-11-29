"""Agent 3 - Review Agent.

Analyseert elke afgesloten trade door hem naast de live grafiek te leggen:
  * wat deed de prijs tijdens de trade (MFE / MAE in R)?
  * wat deed de prijs NA de exit (review_delay_minutes later)?
  * welke timeframes hadden gelijk en welke niet?
Bij verlies stelt hij een diagnose (stop te krap, tegen de trend, te laat ingestapt,
te volatiel, ...) en stuurt hij de Chart Agent bij door diens StrategyParams in
kleine, begrensde stappen aan te passen. Elke wijziging wordt gelogd met reden.
Optioneel schrijft Claude een tekstuele verliesanalyse (alleen adviserend).
"""
from __future__ import annotations

import copy
import json
import logging
import math

import numpy as np

from ..market import MarketData
from ..news import summarize_news
from ..storage import Storage
from ..strategy_params import BOUNDS, StrategyParams

log = logging.getLogger(__name__)

_DEFAULTS = StrategyParams()


class ReviewAgent:
    def __init__(self, params: StrategyParams, params_path, market: MarketData, storage: Storage,
                 lookahead_ms: int, tf_learning_rate: float = 0.05, decay: float = 0.02,
                 min_occurrences: int = 3, window: int = 10, learning: bool = True, llm=None,
                 counterfactual=None, review_cfg=None):
        self.params = params
        self.params_path = params_path
        self.market = market
        self.storage = storage
        self.lookahead_ms = lookahead_ms
        self.lr = tf_learning_rate
        self.decay = decay   # elke review trekken we niet-aangepaste parameters iets terug naar standaard
        # Leren in batches: een diagnose leidt pas tot bijsturing als hij min_occurrences keer
        # voorkomt in de laatste `window` trades (sinds de vorige bijsturing voor die diagnose).
        # Losse trades zijn vooral ruis; zo reageert de agent alleen op terugkerende patronen.
        self.min_occurrences = min_occurrences
        self.window = window
        self.learning = learning
        self.news = None   # NewsService (gezet door de factory als nieuws aan staat)
        self.outlook_targets: list[dict] = []   # lange-termijnvisie van de eigenaar (achterhoofd)
        self.outlook_horizon = 90.0
        self.cf = counterfactual          # Counterfactual (aanpassingen eerst doorrekenen)
        from ..config import ReviewConfig
        self.rc = review_cfg or ReviewConfig()
        self.llm = llm

    # ---------------------------------------------------------- analyse
    def measure(self, trade: dict) -> dict:
        sgn = 1 if trade["side"] == "long" else -1
        entry, r_unit = trade["entry_price"], abs(trade["entry_price"] - trade["initial_stop_loss"])
        during = self.market.candles("1m", trade["entry_time"], trade["exit_time"] + 60_000)
        after = self.market.candles("1m", trade["exit_time"], trade["exit_time"] + self.lookahead_ms)
        m: dict = {"r_unit": r_unit}
        if not during.empty and r_unit > 0:
            fav = (during["high"] - entry) if sgn > 0 else (entry - during["low"])
            adv = (entry - during["low"]) if sgn > 0 else (during["high"] - entry)
            m["mfe_r"] = round(float(fav.max()) / r_unit, 3)
            m["mae_r"] = round(float(adv.max()) / r_unit, 3)
            first = during.head(15)
            adv15 = (entry - first["low"]) if sgn > 0 else (first["high"] - entry)
            fav15 = (first["high"] - entry) if sgn > 0 else (entry - first["low"])
            m["mae_r_15m"] = round(float(adv15.max()) / r_unit, 3)
            m["mfe_r_15m"] = round(float(fav15.max()) / r_unit, 3)
        else:
            m.update(mfe_r=0.0, mae_r=0.0, mae_r_15m=0.0, mfe_r_15m=0.0)
        if not after.empty and r_unit > 0:
            post_fav = (after["high"].max() - entry) if sgn > 0 else (entry - after["low"].min())
            post_adv = (entry - after["low"].min()) if sgn > 0 else (after["high"].max() - entry)
            m["post_mfe_r"] = round(float(post_fav) / r_unit, 3)   # t.o.v. de ENTRY
            m["post_mae_r"] = round(float(post_adv) / r_unit, 3)
            m["post_close_r"] = round(sgn * float(after["close"].iloc[-1] - entry) / r_unit, 3)
            tp_dist_r = abs(trade["take_profit"] - entry) / r_unit
            m["tp_reached_after_exit"] = bool(post_fav >= tp_dist_r * r_unit)
            # richting van de markt over trade + nakijkvenster (in prijs, niet t.o.v. trade)
            m["market_move"] = float(after["close"].iloc[-1] - entry)
        else:
            m.update(post_mfe_r=None, post_mae_r=None, post_close_r=None, tp_reached_after_exit=False,
                     market_move=(trade["exit_price"] - entry))
        return m

    def news_context(self, trade: dict) -> dict:
        """Nieuws in de 6 uur vóór de entry en tijdens de trade."""
        e, x = trade["entry_time"], trade["exit_time"]
        return {"voor_entry": summarize_news(self.storage.news_between(e - 6 * 3_600_000, e), e),
                "tijdens_trade": summarize_news(self.storage.news_between(e, x), x)}

    def diagnose(self, trade: dict, sig: dict | None, m: dict) -> list[dict]:
        """Retourneert een lijst diagnoses: {code, uitleg, adjustments: [(param, delta)]}."""
        p = self.params
        snap = (sig or {}).get("snapshot", {}).get("timeframes", {})
        sgn = 1 if trade["side"] == "long" else -1
        out: list[dict] = []

        def add(code, why, *adj):
            out.append({"code": code, "uitleg": why, "adjustments": list(adj)})

        # parameters zoals ze golden op het moment van het signaal (niet de huidige)
        sp = (sig or {}).get("snapshot", {}).get("params") or p.to_dict()
        real_loss = trade["pnl_r"] <= -0.3
        win = trade["pnl_r"] >= 0.3

        if real_loss:
            if trade["exit_reason"] == "stop_loss" and m.get("tp_reached_after_exit"):
                add("stop_te_krap", "SL geraakt, daarna bereikte de prijs alsnog het TP-niveau: stop lag in de ruis.",
                    ("sl_atr_mult", +0.15))
            if m.get("post_mae_r") is not None and m["post_mae_r"] > 2.0 and m.get("post_close_r", 0) < -1.5:
                add("verkeerde_richting", "Prijs bleef na de stop sterk tegen de trade in bewegen: richting was fout.",
                    ("min_agreement", +0.01))
            if sig and sig.get("forced"):
                add("lage_overtuiging", f"Dagminimum-trade met zwakke confluence ({sig.get('confluence')}).",
                    ("fallback_threshold", +0.02))
            elif sig and abs(sig.get("confluence") or 0) < sp["entry_threshold"] + 0.05:
                add("lage_overtuiging", f"Entry net boven de drempel (confluence {sig.get('confluence')}).",
                    ("entry_threshold", +0.01))
            htf = [snap[tf]["trend"] for tf in ("4h", "1d") if tf in snap]
            if htf and np.mean(htf) * sgn < 0:
                add("tegen_htf_trend", "Trade ging tegen (of zonder) de 4h/1d trend in.",
                    ("w_trend", +0.02), ("require_htf_alignment", True))
            atr5 = snap.get("5m", {}).get("atr_pct")
            if atr5 is not None and atr5 > 0.8 * p.max_entry_atr_pct_5m:
                add("te_volatiel", f"Instap tijdens hoge volatiliteit (ATR5m {atr5:.2f}%).",
                    ("max_entry_atr_pct_5m", -0.03))
            for tf in ("15m", "1h"):
                rsi = snap.get(tf, {}).get("rsi")
                if rsi is not None and ((sgn > 0 and rsi > p.overextended_rsi - 5) or
                                        (sgn < 0 and rsi < 100 - p.overextended_rsi + 5)):
                    add("te_laat_ingestapt", f"RSI({tf}) {rsi:.0f} was al ver in de trade-richting (achter de move aan).",
                        ("overextended_rsi", -1.0), ("w_meanrev", +0.02))
                    break
            if m.get("mae_r_15m", 0) >= 0.9 and m.get("mfe_r_15m", 0) < 0.25:
                add("slechte_timing", "Directe omkeer na entry (binnen 15 min bijna -1R).",
                    ("w_momentum", +0.02))
            adx = snap.get("1h", {}).get("adx")
            if adx is not None and adx < p.min_adx_1h + 4:
                add("zijwaartse_markt", f"Zwakke trend (ADX1h {adx:.1f}).", ("min_adx_1h", +1.0))
            nb, nd = (m.get("news") or {}).get("voor_entry"), (m.get("news") or {}).get("tijdens_trade")
            word = "bearish" if sgn > 0 else "bullish"
            if nb and nb["score"] * sgn < -0.1:
                add("nieuws_tegen_trade", f"Vóór de {trade['side']}-entry was het nieuws {word} "
                    f"({nb[word]} {word} koppen, score {nb['score']:+.2f}).", ("w_news", +0.02))
            elif nd and nd["score"] * sgn < -0.15:
                add("nieuws_tijdens_trade", f"Tijdens de trade kwam {word} nieuws uit "
                    f"({nd[word]} {word} koppen, score {nd['score']:+.2f}).")
            vz = m.get("visie")
            if vz and vz["trade"] == "tegen":
                add("tegen_visie", f"{trade['side'].capitalize()} tegen je lange-termijnvisie in "
                    f"({vz['label']}: ${vz['next_target']:,.0f} rond {vz['next_label']}).".replace(",", "."))
            if m.get("mfe_r", 0) >= 0.8:
                add("winst_weggegeven", f"Trade stond {m['mfe_r']:.1f}R in de plus maar eindigde in verlies.",
                    ("breakeven_at_r", -0.1))
        elif win:
            # voorkom dat de drempel alleen maar stijgt (anders verdwijnen de trades)
            if p.entry_threshold > _DEFAULTS.entry_threshold and not (sig or {}).get("forced"):
                add("winst_drempel_terug", "Winnende trade: drempel iets terug richting standaard.",
                    ("entry_threshold", -0.01))
            if trade["exit_reason"] == "take_profit" and (m.get("post_mfe_r") or 0) > sp["reward_risk"] + 1.5:
                add("tp_te_dichtbij", "Na TP liep de prijs nog ver door.", ("reward_risk", +0.05))
        else:
            # scratch / break-even
            if trade["exit_reason"] == "breakeven" and m.get("tp_reached_after_exit"):
                add("breakeven_te_vroeg", "Uitgestopt op break-even, daarna haalde de prijs alsnog het TP.",
                    ("breakeven_at_r", +0.1))

        if trade["exit_reason"] == "max_hold_time" and m.get("mfe_r", 0) < sp["reward_risk"] * 0.6:
            add("tp_te_ver", "TP werd binnen de maximale houdtijd niet gehaald.", ("reward_risk", -0.05))
        return out

    def update_tf_weights(self, sig: dict | None, m: dict) -> dict:
        """Multiplicatieve gewichtsupdate: timeframes die de echte beweging goed voorspelden
        krijgen meer gewicht, timeframes die ernaast zaten minder."""
        snap = (sig or {}).get("snapshot", {}).get("timeframes", {})
        move = m.get("market_move") or 0.0
        if not snap or m.get("r_unit", 0) <= 0 or abs(move) < 0.3 * m["r_unit"]:
            return {}
        direction = math.copysign(1, move)
        old = dict(self.params.tf_weights)
        for tf, s in snap.items():
            if tf in self.params.tf_weights:
                factor = 1 + self.lr * abs(s["score"]) * (1 if s["score"] * direction > 0 else -1)
                self.params.tf_weights[tf] *= factor
        self.params.clamp()
        return {tf: (old[tf], self.params.tf_weights[tf]) for tf in old
                if abs(old[tf] - self.params.tf_weights[tf]) >= 0.0005}

    def test_adjustments(self, adjustments: list) -> dict | None:
        """Rekent de laatste trades opnieuw door met de voorgestelde parameters."""
        if self.cf is None or not self.rc.test_changes or not adjustments:
            return None
        cand = copy.deepcopy(self.params)
        for name, delta in adjustments:
            if isinstance(delta, bool):
                setattr(cand, name, delta)
            else:
                cand.adjust(name, delta)
        try:
            sigs = self.storage.recent_closed_signals(self.rc.test_trades)
            return self.cf.compare(sigs, self.params, cand)
        except Exception as e:
            log.warning("tegenfeitelijke test mislukt: %s", e)
            return None

    EXIT_STEPS = {"trail_r": 0.25, "partial_fraction": 0.15, "breakeven_at_r": 0.2}

    def tune_exits(self, trade_id: int, now_ms: int) -> list[dict]:
        """Elke `exit_tune_every` trades: trailing-afstand, deel bij eerste winstname en het niveau
        daarvan één stap omhoog/omlaag doorrekenen. Alleen de beste variant wordt overgenomen,
        en alleen als die minstens `test_margin_r` beter was. Eén aanpassing per ronde."""
        if not self.learning or self.cf is None or self.rc.exit_tune_every <= 0:
            return []
        n_closed = len(self.storage.closed_trades())
        if n_closed == 0 or n_closed % self.rc.exit_tune_every:
            return []
        sigs = self.storage.recent_closed_signals(self.rc.test_trades)
        results, best = [], None
        for name, step in self.EXIT_STEPS.items():
            for delta in (step, -step):
                cand = copy.deepcopy(self.params)
                old, new = cand.adjust(name, delta)
                if old == new:
                    continue
                try:
                    res = self.cf.compare(sigs, self.params, cand)
                except Exception as e:
                    log.warning("exit-test %s mislukt: %s", name, e)
                    continue
                results.append({"param": name, "old": old, "new": new, **res})
                if res["n"] >= self.rc.test_min_trades and (best is None or res["verschil_r"] > best["verschil_r"]):
                    best = results[-1]
        self.storage.set_kv("exit_tuning", {"ts": now_ms, "trades": n_closed, "results": results,
                                            "gekozen": best if best and best["verschil_r"] >= self.rc.test_margin_r else None})
        if not best or best["verschil_r"] < self.rc.test_margin_r:
            log.info("Exits getest op %d trades: geen variant duidelijk beter", best["n"] if best else 0)
            return []
        setattr(self.params, best["param"], best["new"])
        reason = f"exit_test ({best['n']} trades: {best['oud_r']:+.2f}R -> {best['nieuw_r']:+.2f}R)"
        self.storage.add_param_change(now_ms, trade_id, best["param"], best["old"], best["new"], reason)
        log.info("Exit aangepast: %s %s -> %s (%s)", best["param"], best["old"], best["new"], reason)
        return [{"param": best["param"], "old": best["old"], "new": best["new"], "reason": "exit_test"}]

    # ------------------------------------------------------------- segmenten
    def segment_stats(self) -> dict:
        """Resultaat per segment: richting, sessie, regime, modus (trend/zijwaarts), verplicht."""
        from .chart_agent import ChartAgent
        stats: dict[str, dict] = {}
        for s in self.storage.recent_closed_signals(500):
            snap = s.get("snapshot") or {}
            regime = (snap.get("regime") or {}).get("name", "onbekend")
            visie = snap.get("visie") or self._visie(s["direction"], s["entry_time"], snap.get("price") or s.get("entry"))
            keys = ChartAgent.segment_keys(s["direction"], snap.get("mode", "trend"), regime, s["entry_time"],
                                           bool(s.get("forced")), visie)
            for k in keys:
                st = stats.setdefault(k, {"n": 0, "sum_r": 0.0, "wins": 0})
                st["n"] += 1
                st["sum_r"] += s["pnl_r"] or 0
                st["wins"] += 1 if (s["pnl_r"] or 0) > 0 else 0
        for st in stats.values():
            st["avg_r"] = round(st["sum_r"] / st["n"], 3)
            st["winrate"] = round(st["wins"] / st["n"], 3)
            st["sum_r"] = round(st["sum_r"], 2)
        return dict(sorted(stats.items()))

    def _visie(self, direction: str, ts: int, price: float | None) -> str:
        from ..outlook import alignment, outlook_view
        if not self.outlook_targets or not price:
            return "neutraal"
        return alignment(outlook_view(self.outlook_targets, ts, price, self.outlook_horizon), direction)

    def block_segments(self, stats: dict, trade_id: int, now_ms: int) -> list[dict]:
        out = []
        if not self.learning:
            return out
        blocked = dict(self.params.blocked_segments or {})
        for k, st in stats.items():
            # nooit een hele richting, sessie of regime blokkeren: alleen specifieke combinaties
            # (bijv. short + Aziatische sessie) en de zijwaarts-modus
            if not ("+" in k or k == "modus:zijwaarts") or k.startswith("neutraal-visie"):
                continue
            if st["n"] >= self.rc.segment_min_trades and st["avg_r"] <= self.rc.segment_block_avg_r \
                    and blocked.get(k, 0) <= now_ms:
                blocked[k] = now_ms + self.rc.segment_block_days * 86_400_000
                out.append({"param": f"blokkade.{k}", "old": 0, "new": 1, "reason": "segment_verliest"})
                self.storage.add_param_change(now_ms, trade_id, f"blokkade.{k}", 0, 1,
                                              f"segment_verliest ({st['n']} trades, gem. {st['avg_r']:+.2f}R)")
                log.info("Segment %s geblokkeerd voor %d dagen (%d trades, gem. %+.2fR)", k,
                         self.rc.segment_block_days, st["n"], st["avg_r"])
        self.params.blocked_segments = {k: v for k, v in blocked.items() if v > now_ms}
        return out

    def update_news_weight(self, m: dict) -> tuple[float, float] | None:
        """Wees het nieuws vóór de entry de goede kant op? Dan krijgt nieuws iets meer gewicht."""
        nb = (m.get("news") or {}).get("voor_entry")
        move = m.get("market_move") or 0.0
        if not nb or abs(nb["score"]) < 0.05 or m.get("r_unit", 0) <= 0 or abs(move) < 0.3 * m["r_unit"]:
            return None
        old, new = self.params.adjust("w_news", 0.02 * min(1.0, abs(nb["score"]) * 2) * (1 if nb["score"] * move > 0 else -1))
        return (old, new) if old != new else None

    def update_futures_weight(self, sig: dict | None, m: dict) -> tuple[float, float] | None:
        """Had het futures-sentiment (funding/OI/long-short) de goede richting? Dan iets meer gewicht."""
        fut = (sig or {}).get("snapshot", {}).get("futures") or {}
        s, move = fut.get("score"), m.get("market_move") or 0.0
        if s is None or abs(s) < 0.05 or m.get("r_unit", 0) <= 0 or abs(move) < 0.3 * m["r_unit"]:
            return None
        old, new = self.params.adjust("w_futures", 0.02 * abs(s) * (1 if s * move > 0 else -1))
        return (old, new) if old != new else None

    # ------------------------------------------------------------ review
    def review(self, trade: dict, now_ms: int) -> dict:
        sig = self.storage.get_signal(trade["signal_id"]) if trade.get("signal_id") else None
        m = self.measure(trade)
        m["news"] = self.news_context(trade)
        if self.outlook_targets:
            from ..outlook import alignment, outlook_view
            v = outlook_view(self.outlook_targets, trade["entry_time"], trade["entry_price"], self.outlook_horizon)
            if v:
                m["visie"] = {**v, "trade": alignment(v, trade["side"])}
        diagnoses = self.diagnose(trade, sig, m)
        applied = []
        recent = self.storage.reviews()[-(self.window - 1):] if self.window > 1 else []
        for d in diagnoses:
            code = d["code"]
            last_applied = self.storage.get_kv(f"applied:{code}") or 0
            prior = sum(1 for r in recent if r["trade_id"] > last_applied and
                        code in {x["code"] for x in json.loads(r["diagnoses"] or "[]")})
            d["count"], d["needed"] = prior + 1, self.min_occurrences
            if not self.learning:
                d["status"] = "alleen_analyse"
                continue
            if d["count"] < self.min_occurrences:
                d["status"] = "afwachten"
                continue
            self.storage.set_kv(f"applied:{code}", trade["id"])
            test = self.test_adjustments(d["adjustments"])
            if test:
                d["test"] = test
                if test["n"] >= self.rc.test_min_trades and test["verschil_r"] < self.rc.test_margin_r:
                    d["status"] = "verworpen_na_test"
                    log.info("Aanpassing voor %s verworpen: op %d trades %+.2fR (oud %+.2fR)", code, test["n"],
                             test["nieuw_r"], test["oud_r"])
                    continue
            d["status"] = "toegepast"
            for name, delta in d["adjustments"]:
                if isinstance(delta, bool):   # schakelaar, geen stap
                    old, new = getattr(self.params, name), delta
                    setattr(self.params, name, delta)
                else:
                    old, new = self.params.adjust(name, delta)
                if old != new:
                    applied.append({"param": name, "old": old, "new": new, "reason": d["code"]})
                    self.storage.add_param_change(now_ms, trade["id"], name, old, new, d["code"])
        touched = {a["param"] for a in applied}
        for name in (BOUNDS if self.learning else ()):
            if name in touched:
                continue
            cur, default = getattr(self.params, name), getattr(_DEFAULTS, name)
            step = round(self.decay * (default - cur), 4)
            if abs(step) >= 0.001:
                old, new = self.params.adjust(name, step)
                applied.append({"param": name, "old": old, "new": new, "reason": "decay_naar_standaard"})
                self.storage.add_param_change(now_ms, trade["id"], name, old, new, "decay_naar_standaard")
        for tf, (old, new) in (self.update_tf_weights(sig, m) if self.learning else {}).items():
            applied.append({"param": f"tf_weights.{tf}", "old": old, "new": new, "reason": "tf_accuracy"})
            self.storage.add_param_change(now_ms, trade["id"], f"tf_weights.{tf}", old, new, "tf_accuracy")
        nw = self.update_news_weight(m) if self.learning else None
        if nw:
            applied.append({"param": "w_news", "old": nw[0], "new": nw[1], "reason": "nieuws_nauwkeurigheid"})
            self.storage.add_param_change(now_ms, trade["id"], "w_news", nw[0], nw[1], "nieuws_nauwkeurigheid")
        fw = self.update_futures_weight(sig, m) if self.learning else None
        if fw:
            applied.append({"param": "w_futures", "old": fw[0], "new": fw[1], "reason": "futures_accuracy"})
            self.storage.add_param_change(now_ms, trade["id"], "w_futures", fw[0], fw[1], "futures_accuracy")
        applied += self.tune_exits(trade["id"], now_ms)
        stats = self.segment_stats()
        self.storage.set_kv("segments", stats)
        applied += self.block_segments(stats, trade["id"], now_ms)
        self.params.clamp()
        if applied:
            self.params.version += 1
        self.params.save(self.params_path)

        llm_text = None
        if self.llm is not None and trade["pnl"] < 0:
            llm_text = self.llm.analyze_loss(trade, sig, m, diagnoses, self.market)

        outcome = "win" if trade["pnl"] > 0 else "loss"
        self.storage.add_review({
            "trade_id": trade["id"], "ts": now_ms, "outcome": outcome,
            "mfe_r": m.get("mfe_r"), "mae_r": m.get("mae_r"),
            "diagnoses": [{k: v for k, v in d.items()} for d in diagnoses],
            "adjustments": applied, "llm_analysis": llm_text,
            "news": {**m["news"], "visie": m.get("visie")},
        })
        self.storage.update_trade(trade["id"], reviewed=1)
        log.info("REVIEW trade #%s (%s, %.2fR): %s | %d aanpassingen",
                 trade["id"], outcome, trade["pnl_r"],
                 ", ".join(d["code"] for d in diagnoses) or "geen bijzonderheden", len(applied))
        return {"trade_id": trade["id"], "outcome": outcome, "metrics": m,
                "diagnoses": diagnoses, "adjustments": applied, "llm": llm_text}

    def stats(self) -> dict:
        trades = self.storage.closed_trades()
        if not trades:
            return {"trades": 0}
        pnl = [t["pnl"] for t in trades]
        rs = [t["pnl_r"] for t in trades]
        wins = [x for x in pnl if x > 0]
        losses = [x for x in pnl if x <= 0]
        return {
            "trades": len(trades), "winrate": round(len(wins) / len(trades), 3),
            "total_pnl": round(sum(pnl), 2), "avg_r": round(float(np.mean(rs)), 3),
            "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) != 0 else None,
        }

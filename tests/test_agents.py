import pandas as pd
import pytest

from tradingagent.agents.chart_agent import ChartAgent, Signal
from tradingagent.agents.execution_agent import ExecutionAgent
from tradingagent.agents.review_agent import ReviewAgent
from tradingagent.backtest import run_backtest
from tradingagent.brokers import PaperBroker
from tradingagent.config import Config
from tradingagent.market import HistoricalMarketData
from tradingagent.storage import Storage
from tradingagent.strategy_params import BOUNDS, StrategyParams


# ---------------------------------------------------------------- helpers
class FakeMarket(HistoricalMarketData):
    """Markt met handmatig opgegeven 1m candles."""

    def __init__(self, candles: list[tuple]):
        df = pd.DataFrame(candles, columns=["ts", "open", "high", "low", "close", "volume"])
        df.index = df["ts"]
        super().__init__({"1m": df})


def mk_signal(direction="long", entry=50_000.0, sl=49_500.0, tp=51_000.0, ts=0, conf=0.5):
    return Signal(ts=ts, direction=direction, confluence=conf if direction == "long" else -conf,
                  confidence=conf, agreement=0.8, entry=entry, stop_loss=sl, take_profit=tp, breakeven_at_r=1.0)


def mk_exec(market, tmp_path, **risk):
    cfg = Config(data_dir=str(tmp_path))
    for k, v in risk.items():
        setattr(cfg.risk, k, v)
    cfg.risk.slippage_pct = 0.0
    st = Storage(":memory:")
    broker = PaperBroker(market, st, cfg.risk)
    return ExecutionAgent(cfg.risk, broker, st, "paper", review_delay_ms=0), st, cfg


T0 = 1_700_000_000_000 - 1_700_000_000_000 % 60_000


# ------------------------------------------------------------ chart agent
def test_chart_agent_long_in_uptrend(uptrend):
    agent = ChartAgent(StrategyParams())
    md = HistoricalMarketData(uptrend)
    end = int(uptrend["1m"]["ts"].iloc[-1]) + 60_000
    frames = md.frames(end)
    sig = agent.analyze(frames, end, threshold=0.05, relaxed=True)
    assert sig.confluence > 0
    assert set(sig.snapshot["timeframes"]) == {"1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w"}
    if sig.actionable:
        assert sig.direction == "long"
        assert sig.stop_loss < sig.entry < sig.take_profit
        risk = sig.entry - sig.stop_loss
        assert sig.take_profit - sig.entry == pytest.approx(2.0 * risk, rel=1e-3)


def test_chart_agent_insufficient_data():
    sig = ChartAgent(StrategyParams()).analyze({}, 0)
    assert not sig.actionable and "onvoldoende data" in sig.reasons


# -------------------------------------------------------- execution agent
def test_position_sizing_risks_one_percent(tmp_path):
    market = FakeMarket([(T0 - 60_000, 50_000, 50_000, 50_000, 50_000, 1)])
    ex, st, cfg = mk_exec(market, tmp_path, max_leverage=10)
    ok, reason, amount = ex.evaluate(mk_signal(), T0)
    assert ok, reason
    fee = 50_000 * 2 * cfg.risk.taker_fee_pct / 100
    loss_if_stopped = amount * (500 + fee)
    assert loss_if_stopped == pytest.approx(50.0, rel=0.02)   # 50 USDT bij de start


def test_leverage_cap(tmp_path):
    market = FakeMarket([(T0 - 60_000, 50_000, 50_000, 50_000, 50_000, 1)])
    ex, *_ = mk_exec(market, tmp_path, max_leverage=1.0)
    ok, reason, amount = ex.evaluate(mk_signal(sl=49_900, tp=50_600), T0)   # krappe stop -> grote size
    assert ok, reason
    assert amount * 50_000 <= 2_000 + 1e-6


@pytest.mark.parametrize("sig,expect", [
    (mk_signal(sl=50_100), "verkeerde kant"),
    (mk_signal(sl=47_000, tp=60_000), "te ver"),
    (mk_signal(tp=50_300), "reward/risk"),
])
def test_rejects_bad_signals(tmp_path, sig, expect):
    market = FakeMarket([(T0 - 60_000, 50_000, 50_000, 50_000, 50_000, 1)])
    ex, *_ = mk_exec(market, tmp_path)
    ok, reason, _ = ex.evaluate(sig, T0)
    assert not ok and expect in reason


def test_daily_loss_limit_and_kill_switch(tmp_path):
    market = FakeMarket([(T0 - 60_000, 50_000, 50_000, 50_000, 50_000, 1)])
    ex, st, cfg = mk_exec(market, tmp_path)
    st.set_kv("peak_equity", 2_000.0)
    loss = {"side": "long", "status": "closed", "entry_time": T0 - 1000, "exit_time": T0 - 500,
            "entry_price": 1, "amount": 1}
    st.add_trade({**loss, "pnl": -120.0})            # nog $30 over tot de limiet van $150
    ok, reason, amount = ex.evaluate(mk_signal(), T0)
    assert ok and "dagbudget 30.00" in reason
    fee = 50_000 * 2 * cfg.risk.taker_fee_pct / 100
    assert amount * (500 + fee) <= 30.0 + 1e-6       # risico beperkt tot het restbudget
    st.add_trade({**loss, "pnl": -30.0})             # -$150 vandaag
    ok, reason, _ = ex.evaluate(mk_signal(), T0)
    assert not ok and "dagverlies" in reason
    st.add_trade({**loss, "pnl": -250.0})            # equity 1600 -> drawdown 20%
    ok, reason, _ = ex.evaluate(mk_signal(), T0)
    assert not ok and "drawdown" in reason and st.get_kv("halted")


def test_adaptive_risk_after_losing_streak(tmp_path):
    market = FakeMarket([(T0 - 60_000, 50_000, 50_000, 50_000, 50_000, 1)])
    ex, st, cfg = mk_exec(market, tmp_path, max_daily_loss_usd=1000)
    assert ex.risk_pct(2_000, 2_000)[0] == pytest.approx(2.5)        # $50 van $2000
    for i in range(3):
        st.add_trade({"side": "long", "status": "closed", "entry_time": T0 - 10_000_000 + i,
                      "exit_time": T0 - 9_000_000, "pnl": -20.0, "entry_price": 1, "amount": 1})
    pct, why = ex.risk_pct(ex.equity(), 2_000)
    assert pct == pytest.approx(2.5 * 0.5 * 0.9)   # 3 verliezen (x0.5) en 3% drawdown (x0.9)
    assert "verliesreeks 3" in why
    st.add_trade({"side": "long", "status": "closed", "entry_time": T0 - 5_000_000,
                  "exit_time": T0 - 4_000_000, "pnl": 30.0, "entry_price": 1, "amount": 1})
    assert ex.risk_pct(2_000, 2_000)[0] == pytest.approx(2.5)   # winst -> weer vol risico


def test_peak_resets_when_capital_changes(tmp_path):
    market = FakeMarket([(T0 - 60_000, 50_000, 50_000, 50_000, 50_000, 1)])
    ex, st, cfg = mk_exec(market, tmp_path)
    st.set_kv("peak_equity", 10_000.0)          # piek van een oude config met $10.000
    st.set_kv("peak_capital", 10_000.0)
    ok, reason, _ = ex.evaluate(mk_signal(), T0)
    assert ok, reason                            # geen onterechte kill switch
    assert ex.state(T0)["drawdown_pct"] == 0.0


# ----------------------------------------------------------- paper broker
def _run_trade(tmp_path, candles, sig):
    market = FakeMarket([(T0 - 60_000, 50_000, 50_000, 50_000, 50_000, 1)] + candles)
    ex, st, _ = mk_exec(market, tmp_path)
    market.clock_ms = T0
    ex.execute(sig, None, T0)
    end = candles[-1][0] + 60_000
    market.clock_ms = end
    return ex.manage(end), st


def test_take_profit_hit(tmp_path):
    closed, _ = _run_trade(tmp_path, [(T0, 50_000, 50_400, 49_900, 50_300, 1),
                                      (T0 + 60_000, 50_300, 51_100, 50_200, 51_000, 1)], mk_signal(sl=49_500, tp=51_000))
    assert closed["exit_reason"] == "take_profit" and closed["pnl"] > 0
    assert closed["pnl_r"] == pytest.approx(2.0, abs=0.15)


def test_stop_loss_hit_and_conservative_same_candle(tmp_path):
    closed, _ = _run_trade(tmp_path, [(T0, 50_000, 51_200, 49_400, 50_000, 1)], mk_signal())
    assert closed["exit_reason"] == "stop_loss"
    assert closed["pnl_r"] == pytest.approx(-1.0, abs=0.15)


def test_breakeven_move(tmp_path):
    closed, _ = _run_trade(tmp_path, [(T0, 50_000, 50_550, 49_950, 50_500, 1),      # +1.1R -> BE
                                      (T0 + 60_000, 50_500, 50_510, 49_800, 49_900, 1)],
                           mk_signal())
    assert closed["exit_reason"] == "breakeven"
    assert abs(closed["pnl"]) < 5


def test_short_trade(tmp_path):
    closed, _ = _run_trade(tmp_path, [(T0, 50_000, 50_100, 48_900, 49_000, 1)],
                           mk_signal("short", sl=50_500, tp=49_000))
    assert closed["exit_reason"] == "take_profit" and closed["pnl"] > 0


# ----------------------------------------------------------- review agent
def test_review_widens_stop_when_stopped_out_before_tp(tmp_path):
    candles = [(T0, 50_000, 50_050, 49_450, 49_500, 1)]            # SL geraakt
    candles += [(T0 + i * 60_000, 49_600, 51_200, 49_550, 51_100, 1) for i in range(1, 30)]  # daarna TP
    market = FakeMarket([(T0 - 60_000, 50_000, 50_000, 50_000, 50_000, 1)] + candles)
    ex, st, cfg = mk_exec(market, tmp_path)
    params = StrategyParams()
    sig = mk_signal(ts=T0)
    sig.snapshot = {"timeframes": {"4h": {"trend": 1.0, "score": 0.5}, "1h": {"trend": 1, "score": 0.4, "adx": 30}},
                    "params": params.to_dict()}
    sid = st.add_signal(sig.to_dict(), "executed", "")
    market.clock_ms = T0
    ex.execute(sig, sid, T0)
    market.clock_ms = T0 + 60_000
    trade = ex.manage(T0 + 60_000)
    assert trade["exit_reason"] == "stop_loss"
    market.clock_ms = T0 + 40 * 60_000
    ra = ReviewAgent(params, tmp_path / "p.json", market, st, lookahead_ms=35 * 60_000)
    res = ra.review(trade, market.clock_ms)
    codes = [d["code"] for d in res["diagnoses"]]
    assert "stop_te_krap" in codes
    assert params.sl_atr_mult > StrategyParams().sl_atr_mult
    assert st.param_changes() and st.get_trade(trade["id"])["reviewed"] == 1


def test_params_stay_in_bounds():
    p = StrategyParams()
    for _ in range(500):
        for name in BOUNDS:
            p.adjust(name, 10)
    p.clamp()
    for name, (lo, hi) in BOUNDS.items():
        assert lo <= getattr(p, name) <= hi
    p.tf_weights = {k: (100 if k == "1m" else 0.0) for k in p.tf_weights}
    p.clamp()
    assert sum(p.tf_weights.values()) == pytest.approx(1.0, abs=1e-3)
    assert max(p.tf_weights.values()) <= 0.41


def test_params_persist(tmp_path):
    p = StrategyParams()
    p.adjust("entry_threshold", 0.1)
    p.save(tmp_path / "x.json")
    assert StrategyParams.load(tmp_path / "x.json").entry_threshold == pytest.approx(0.45)


# ---------------------------------------------------------- orchestrator
def test_backtest_respects_daily_quota(randomwalk, tmp_path):
    cfg = Config(data_dir=str(tmp_path))
    end = int(randomwalk["1m"]["ts"].iloc[-1])
    start = end - 4 * 86_400_000
    start -= start % 86_400_000
    res = run_backtest(cfg, randomwalk, start, end, step_minutes=5)
    for day, n in res["trades_per_day"].items():
        assert n <= cfg.schedule.max_trades_per_day, day
    full_days = [d for d in res["trades_per_day"]]
    assert len(full_days) >= 3          # minstens 1 trade op (bijna) elke dag
    times = sorted(t["entry_time"] for t in res["trades"])
    assert all(b - a >= cfg.schedule.cooldown_minutes * 60_000 for a, b in zip(times, times[1:]))
    # nooit twee posities tegelijk
    for a, b in zip(res["trades"], res["trades"][1:]):
        assert b["entry_time"] >= a["exit_time"]


# --------------------------------------------------------------- dashboard
def test_dashboard_state(tmp_path):
    from tradingagent.dashboard.server import build_state

    cfg = Config(data_dir=str(tmp_path))
    st = Storage(tmp_path / "d.db")
    st.add_trade({"side": "long", "status": "closed", "entry_time": T0, "exit_time": T0 + 60_000,
                  "entry_price": 50_000, "exit_price": 50_500, "amount": 0.1, "pnl": 48.0, "pnl_r": 1.9,
                  "exit_reason": "take_profit"})
    st.set_kv("chart_state", {"direction": "none", "confluence": 0.1})
    st.set_kv("heartbeat", T0)
    s = build_state(cfg, tmp_path / "d.db")
    assert s["review"]["stats"]["trades"] == 1 and s["review"]["stats"]["winrate"] == 1.0
    assert s["equity_curve"][-1][1] == pytest.approx(2_048.0)
    assert s["chart"]["confluence"] == 0.1 and s["meta"]["heartbeat"] == T0
    assert "error" in build_state(cfg, tmp_path / "bestaat_niet.db")

"""Automated trading loop: direction, daily limits, kill switch, paper + broker adapter."""

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from app import autotrader, server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPLAY = os.path.join(ROOT, "backend", "data", "replay_sample.json")
NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def test_limits():
    auto = {"realized_pnl": 10.0, "pending_live": []}
    assert "profit target" in autotrader.limit_breached(auto, {"daily_profit_target": 10})
    assert autotrader.limit_breached(auto, {"daily_profit_target": 0, "daily_loss_limit": 0}) == ""
    losing = {"realized_pnl": -3.0, "pending_live": [{"stake": 2.0}]}
    assert "loss limit" in autotrader.limit_breached(losing, {"daily_loss_limit": 5})
    assert autotrader.limit_breached(losing, {"daily_loss_limit": 6}) == ""


def test_pick_entries_respects_direction_held_and_room():
    market = [
        {"symbol": "A", "decision": "BUY"},
        {"symbol": "B", "decision": "SELL"},
        {"symbol": "C", "decision": "BUY"},
        {"symbol": "D", "decision": "HOLD"},
    ]
    held = [{"symbol": "A"}]
    picks = autotrader.pick_entries(market, held, {"trade_direction": "buy", "max_open_positions": 6}, 1)
    assert [row["symbol"] for row in picks] == ["C"]
    picks = autotrader.pick_entries(market, [], {"trade_direction": "both", "max_open_positions": 2}, 0)
    assert [row["symbol"] for row in picks] == ["A", "B"]


def test_roll_day_resets_counters():
    auto = {"day": "2026-01-04", "realized_pnl": -9.0, "trades_today": 4, "halted_reason": "x"}
    autotrader.roll_day(auto, NOW)
    assert auto["day"] == "2026-01-05" and auto["realized_pnl"] == 0.0
    assert auto["trades_today"] == 0 and auto["halted_reason"] == "" and auto["loss_streak"] == 0


def test_paper_pnl_sign():
    position = {"entry_price": 1.0, "exposure": 100.0, "side": "SELL"}
    assert autotrader.paper_pnl(position, 0.99) == 1.0


@pytest.fixture
def client():
    server.app.config.update(TESTING=True)
    with server.app.test_client() as test_client:
        test_client.post("/api/reset")
        test_client.post(
            "/api/config",
            json={
                "symbols": [{"symbol": "frxEURUSD", "asset_class": "FOREX"}],
                "market_source": "replay",
                "market_replay_file": REPLAY,
                "auto_hold_minutes": 10,
            },
        )
        yield test_client
        test_client.post("/api/auto/stop")


def replay_decision():
    state = server.load_state()
    server.run_market_scan(state)
    return server.market_view(state["settings"])[0]["decision"]


def test_paper_loop_opens_then_closes_after_hold(client):
    decision = replay_decision()
    assert decision in {"BUY", "SELL"}, "replay fixture should produce a signal"
    assert client.post("/api/auto/start", json={"mode": "paper"}).status_code == 200
    auto = server.auto_trade_tick(now=NOW)
    state = server.load_state()
    assert auto["trades_today"] == 1
    assert [p["symbol"] for p in state["portfolio"] if p["auto"]] == ["frxEURUSD"]
    server.auto_trade_tick(now=datetime.now(timezone.utc) + timedelta(minutes=11))
    types = [row["type"] for row in server.load_state()["trade_history"]]
    assert "AUTO_CLOSE" in types and "AUTO_OPEN" in types and "AUTO_START" in types


def test_direction_filter_blocks_signal(client):
    decision = replay_decision()
    client.post("/api/config", json={"trade_direction": "sell" if decision == "BUY" else "buy"})
    client.post("/api/auto/start", json={"mode": "paper"})
    assert server.auto_trade_tick(now=NOW)["trades_today"] == 0


def test_stop_is_a_kill_switch(client):
    client.post("/api/auto/start", json={"mode": "paper"})
    client.post("/api/auto/stop")
    auto = server.auto_trade_tick(now=NOW)
    assert auto["running"] is False and auto["trades_today"] == 0
    assert server.load_state()["portfolio"] == []


def test_live_requires_opt_in(client):
    response = client.post("/api/auto/start", json={"mode": "live"})
    assert response.status_code == 400 and "live trading" in response.get_json()["error"].lower()


class FakeBroker:
    name = "fake"
    profit = None

    def open_trade(self, *, symbol, side, amount, **options):
        return {"ref": "42", "price": amount, "contract_type": "CALL"}

    def trade_status(self, ref):
        return {"settled": FakeBroker.profit is not None, "profit": FakeBroker.profit}

    def close(self):
        pass


def test_live_loop_uses_broker_adapter_and_halts_on_loss(client, monkeypatch):
    monkeypatch.setattr(server, "live_broker_from_settings", lambda settings: FakeBroker())
    client.post("/api/config", json={"live_trading_enabled": True, "live_trade_stake": 2, "daily_loss_limit": 2})
    assert client.post("/api/auto/start", json={"mode": "live"}).status_code == 200
    FakeBroker.profit = None
    auto = server.auto_trade_tick(now=NOW)
    assert [item["ref"] for item in auto["pending_live"]] == ["42"]
    assert "loss limit" in server.auto_trade_tick(now=NOW)["halted_reason"]
    FakeBroker.profit = -2.0
    auto = server.auto_trade_tick(now=NOW)
    assert auto["realized_pnl"] == -2.0 and auto["pending_live"] == []
    assert auto["trades_today"] == 1
    types = [row["type"] for row in server.load_state()["trade_history"]]
    assert "LIVE_SETTLED" in types and "AUTO_HALT" in types


def test_guards_halt_or_pause():
    auto = autotrader.default_auto_state()
    assert autotrader.blocking_reason(auto, {}, NOW) == ("", False)
    auto["trades_today"] = 3
    assert autotrader.blocking_reason(auto, {"max_trades_per_day": 3}, NOW)[1] is True
    auto = autotrader.default_auto_state()
    for pnl in (-1, -1):
        autotrader.record_close(
            auto, {"loss_cooldown_minutes": 15}, symbol="A", side="BUY", pnl=pnl, now=NOW, mode="paper"
        )
    reason, halt = autotrader.blocking_reason(auto, {"max_loss_streak": 2}, NOW)
    assert "2 losses in a row" in reason and halt
    reason, halt = autotrader.blocking_reason(auto, {}, NOW + timedelta(minutes=5))
    assert "Cooling down" in reason and not halt
    assert autotrader.blocking_reason(auto, {}, NOW + timedelta(minutes=16)) == ("", False)


def test_trading_hours_window():
    assert autotrader.in_trading_hours(NOW, 8, 17)
    assert not autotrader.in_trading_hours(NOW, 13, 17)
    assert autotrader.in_trading_hours(NOW, 22, 13)
    assert not autotrader.in_trading_hours(NOW, 22, 6)
    assert autotrader.in_trading_hours(NOW, 0, 0)
    hours = {"trading_hours_start": 13, "trading_hours_end": 17}
    reason, halt = autotrader.blocking_reason(autotrader.default_auto_state(), hours, NOW)
    assert "Outside trading hours (13:00-17:00 UTC)" in reason and not halt


def test_record_close_and_performance():
    auto = autotrader.default_auto_state()
    for symbol, pnl in (("A", 2.0), ("A", -1.0), ("B", 0.5)):
        autotrader.record_close(auto, {}, symbol=symbol, side="BUY", pnl=pnl, now=NOW, mode="paper")
    assert auto["realized_pnl"] == 1.5 and auto["wins_today"] == 2 and auto["losses_today"] == 1
    assert auto["loss_streak"] == 0
    stats = autotrader.performance(auto["closed_trades"])
    assert stats["trades"] == 3 and stats["equity_curve"] == [2.0, 1.0, 1.5]
    assert stats["by_symbol"][0] == {"symbol": "A", "trades": 2, "wins": 1, "pnl": 1.0, "win_rate": 0.5}


def test_daily_summary_event_on_rollover(client):
    client.post("/api/auto/start", json={"mode": "paper"})
    state = server.load_state()
    state["auto_trader"].update({"day": "2026-01-04", "trades_today": 2, "wins_today": 1, "losses_today": 1,
                                 "realized_pnl": 0.4})
    server.save_state(state)
    auto = server.auto_trade_tick(now=NOW)
    assert auto["day"] == "2026-01-05"
    summary = [row for row in server.load_state()["trade_history"] if row["type"] == "DAILY_SUMMARY"]
    assert summary and summary[0]["note"].startswith("2026-01-04: 2 trades opened, 1 won / 1 lost")


def test_max_trades_per_day_halts(client):
    client.post("/api/config", json={"max_trades_per_day": 1})
    client.post("/api/auto/start", json={"mode": "paper"})
    assert server.auto_trade_tick(now=NOW)["trades_today"] == 1
    assert "Max trades per day" in server.auto_trade_tick(now=NOW)["halted_reason"]
    assert server.bootstrap_payload(server.load_state())["auto_performance"]["trades"] == 0


def test_backtest_payout_scoring(client):
    client.post("/api/backtests/run", json={"payout_pct": 85, "candle_count": 1000})
    result = server.load_state()["last_backtest"]["candle_backtest"]["results"][0]
    assert result["trades"] > 0
    assert result["break_even_win_rate"] == round(1 / 1.85, 4)
    assert result["net_per_stake"] == round(result["wins"] * 0.85 - result["losses"], 4)
    assert len(result["equity_curve"]) == result["trades"]


def test_cli_backtest(capsys):
    from app import cli

    code = cli.main(["backtest", "--replay", REPLAY, "--symbol", "frxEURUSD", "--payout", "85", "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 0 and report["results"][0]["symbol"] == "frxEURUSD" and report["results"][0]["payout"] == 0.85
    assert cli.main(["backtest", "--replay", REPLAY, "--symbol", "frxEURUSD"]) == 0
    assert "net/$1" not in capsys.readouterr().out


def test_early_exit_spike_grab_trailing_and_reversal():
    base = {
        "active_exit_enabled": True,
        "early_take_profit_pct": 60.0,
        "early_stop_loss_pct": 50.0,
        "spike_grab_enabled": True,
        "spike_grab_min_profit_pct": 25.0,
        "trailing_profit_enabled": True,
        "trailing_arm_pct": 30.0,
        "trailing_pullback_pct": 12.0,
        "reversal_exit_enabled": True,
    }
    item = {"symbol": "frxXAUUSD", "side": "BUY", "stake": 1.0}

    # Disabled when active_exit_enabled is False or broker disallows early sell
    assert autotrader.evaluate_early_exit(item, {"is_valid_to_sell": True, "unrealized_profit": 0.8}, None, {}) is None
    assert autotrader.evaluate_early_exit(item, {"is_valid_to_sell": False, "unrealized_profit": 0.8}, None, base) is None

    # Spike grab on a long stretched candle before retest
    reason = autotrader.evaluate_early_exit(
        dict(item),
        {"is_valid_to_sell": True, "unrealized_profit": 0.30},
        {"decision": "BUY", "candle_quality": "stretched", "distance_to_band": 0.5},
        base,
    )
    assert reason and "Spike grab" in reason

    # Trailing profit lock: lets a clean runner climb, exits on pullback from peak
    runner = dict(item)
    clean_sig = {"decision": "BUY", "candle_quality": "clean", "distance_to_band": 0.4}
    assert autotrader.evaluate_early_exit(runner, {"is_valid_to_sell": True, "unrealized_profit": 0.35}, clean_sig, base) is None
    assert autotrader.evaluate_early_exit(runner, {"is_valid_to_sell": True, "unrealized_profit": 0.52}, clean_sig, base) is None
    assert runner["peak_profit"] == 0.52
    reason = autotrader.evaluate_early_exit(runner, {"is_valid_to_sell": True, "unrealized_profit": 0.39}, clean_sig, base)
    assert reason and "Trailing profit lock" in reason

    # Reversal exit when chart flips to opposite direction
    reason = autotrader.evaluate_early_exit(
        dict(item),
        {"is_valid_to_sell": True, "unrealized_profit": -0.15},
        {"decision": "SELL", "candle_quality": "clean", "distance_to_band": 0.3},
        base,
    )
    assert reason and "Chart reversed to SELL" in reason

    # Hard early stop-loss
    reason = autotrader.evaluate_early_exit(
        dict(item),
        {"is_valid_to_sell": True, "unrealized_profit": -0.55},
        {"decision": "HOLD", "candle_quality": "clean", "distance_to_band": 0.3},
        base,
    )
    assert reason and "Early stop-loss" in reason


def test_winning_scale_in_stacks_only_on_winners_with_spacing():
    market = [{"symbol": "frxXAUUSD", "decision": "BUY"}]
    settings = {
        "trade_direction": "both",
        "max_open_positions": 6,
        "max_positions_per_symbol": 2,
        "scale_in_min_profit_pct": 20.0,
        "scale_in_cooldown_minutes": 5,
    }
    # Losing trade -> never scale in
    losing = [{"symbol": "frxXAUUSD", "side": "BUY", "stake": 1.0, "unrealized_profit": -0.2,
               "opened_at": autotrader.iso(NOW - timedelta(minutes=10))}]
    assert autotrader.pick_entries(market, losing, settings, 1, now=NOW) == []

    # Winning trade but too recent -> wait for cooldown spacing
    too_soon = [{"symbol": "frxXAUUSD", "side": "BUY", "stake": 1.0, "unrealized_profit": 0.3,
                 "opened_at": autotrader.iso(NOW - timedelta(minutes=2))}]
    assert autotrader.pick_entries(market, too_soon, settings, 1, now=NOW) == []

    # Winning trade past cooldown -> scale in!
    winning = [{"symbol": "frxXAUUSD", "side": "BUY", "stake": 1.0, "unrealized_profit": 0.25,
                "opened_at": autotrader.iso(NOW - timedelta(minutes=6))}]
    picks = autotrader.pick_entries(market, winning, settings, 1, now=NOW)
    assert [row["symbol"] for row in picks] == ["frxXAUUSD"]

    # Old trade winning, but MOST RECENT trade is losing -> do NOT stack into a pullback!
    pullback_stack = [
        {"symbol": "frxXAUUSD", "side": "BUY", "stake": 1.0, "unrealized_profit": 0.30,
         "opened_at": autotrader.iso(NOW - timedelta(minutes=30))},
        {"symbol": "frxXAUUSD", "side": "BUY", "stake": 1.0, "unrealized_profit": -0.10,
         "opened_at": autotrader.iso(NOW - timedelta(minutes=8))},
    ]
    assert autotrader.pick_entries(market, pullback_stack, {**settings, "max_positions_per_symbol": 3}, 2, now=NOW) == []

    # Already at max_positions_per_symbol -> stop stacking
    assert autotrader.pick_entries(market, winning + winning, settings, 2, now=NOW) == []


class GuardianFakeBroker:
    name = "fake"
    next_id = 100
    unrealized = None
    valid_to_sell = True
    sold_refs = []

    def open_trade(self, *, symbol, side, amount, **options):
        GuardianFakeBroker.next_id += 1
        return {"ref": str(GuardianFakeBroker.next_id), "price": amount, "contract_type": "CALL"}

    def trade_status(self, ref):
        return {
            "settled": False,
            "profit": None,
            "unrealized_profit": GuardianFakeBroker.unrealized,
            "is_valid_to_sell": GuardianFakeBroker.valid_to_sell,
        }

    def sell_early(self, ref, stake=0.0, price=0.0):
        GuardianFakeBroker.sold_refs.append(ref)
        return {"profit": float(GuardianFakeBroker.unrealized or 0.0), "sold_for": stake + float(GuardianFakeBroker.unrealized or 0.0)}

    def close(self):
        pass


def test_live_loop_early_exit_and_instant_reentry(client, monkeypatch):
    GuardianFakeBroker.next_id = 100
    GuardianFakeBroker.sold_refs = []
    GuardianFakeBroker.unrealized = 0.0
    GuardianFakeBroker.valid_to_sell = True
    monkeypatch.setattr(server, "live_broker_from_settings", lambda settings: GuardianFakeBroker())
    client.post(
        "/api/config",
        json={
            "live_trading_enabled": True,
            "live_trade_stake": 1.0,
            "active_exit_enabled": True,
            "early_take_profit_pct": 40.0,
        },
    )
    assert client.post("/api/auto/start", json={"mode": "live"}).status_code == 200
    auto = server.auto_trade_tick(now=NOW)
    assert [item["ref"] for item in auto["pending_live"]] == ["101"]

    # Price surges to +$0.45 (+45% >= +40% TP) -> sells 101 early AND immediately re-enters 102 on the same tick!
    GuardianFakeBroker.unrealized = 0.45
    auto = server.auto_trade_tick(now=NOW + timedelta(minutes=1))
    assert GuardianFakeBroker.sold_refs == ["101"]
    assert auto["realized_pnl"] == 0.45
    assert [item["ref"] for item in auto["pending_live"]] == ["102"]
    notes = [row["note"] for row in server.load_state()["trade_history"] if row["type"] == "LIVE_SETTLED"]
    assert any("closed early" in note and "Early take-profit" in note for note in notes)


def test_market_closed_auto_pause_and_dynamic_stake():
    # Parse Deriv market-closed window
    until = autotrader.parse_market_closed_until(
        "Trading is not available from 21:00:00 to 23:59:59.",
        datetime(2026, 11, 19, 21, 15, tzinfo=timezone.utc),
    )
    assert until == "2026-11-20T00:00:59Z"

    # pick_entries skips paused symbols until reopen time
    market = [{"symbol": "frxXAUUSD", "decision": "SELL"}]
    paused = {"frxXAUUSD": until}
    assert autotrader.pick_entries(
        market, [], {"trade_direction": "both", "max_open_positions": 6}, 0,
        now=datetime(2026, 11, 19, 22, 0, tzinfo=timezone.utc),
        symbol_paused_until=paused,
    ) == []
    assert len(autotrader.pick_entries(
        market, [], {"trade_direction": "both", "max_open_positions": 6}, 0,
        now=datetime(2026, 11, 20, 0, 5, tzinfo=timezone.utc),
        symbol_paused_until=paused,
    )) == 1

    # Auto-compounding dynamic stake sizing
    dyn = {
        "live_trade_stake": 1.0,
        "dynamic_stake_enabled": True,
        "dynamic_stake_pct": 2.0,
        "dynamic_stake_min": 0.50,
        "dynamic_stake_max": 5.0,
    }
    assert autotrader.resolve_live_stake(dyn, 100.0) == 2.0
    assert autotrader.resolve_live_stake(dyn, 10.0) == 0.50  # clamped to min
    assert autotrader.resolve_live_stake(dyn, 1000.0) == 5.0  # clamped to max
    assert autotrader.resolve_live_stake({**dyn, "dynamic_stake_enabled": False}, 100.0) == 1.0


def test_manual_early_close_and_guardian_fast_tick(client, monkeypatch):
    GuardianFakeBroker.next_id = 200
    GuardianFakeBroker.sold_refs = []
    GuardianFakeBroker.unrealized = 0.20
    GuardianFakeBroker.valid_to_sell = True
    monkeypatch.setattr(server, "live_broker_from_settings", lambda settings: GuardianFakeBroker())
    client.post(
        "/api/config",
        json={
            "live_trading_enabled": True,
            "live_trade_stake": 1.0,
            "active_exit_enabled": True,
            "early_take_profit_pct": 50.0,
        },
    )
    client.post("/api/auto/start", json={"mode": "live"})
    auto = server.auto_trade_tick(now=NOW)
    assert [item["ref"] for item in auto["pending_live"]] == ["201"]

    # Fast guardian tick updates unrealized_profit & peak_profit without full scan
    auto = server.guardian_tick(now=NOW + timedelta(seconds=10))
    assert auto["pending_live"][0]["unrealized_profit"] == 0.20
    assert auto["pending_live"][0]["peak_profit"] == 0.20

    # Manual 1-click early close via API works on Deriv-style contracts
    resp = client.post("/api/live-positions/201/close")
    assert resp.status_code == 200
    assert GuardianFakeBroker.sold_refs == ["201"]
    assert server.load_state()["auto_trader"]["pending_live"] == []


def test_stop_and_reverse_flips_on_reversal(client, monkeypatch):
    decision = replay_decision()
    opposite = "SELL" if decision == "BUY" else "BUY"
    GuardianFakeBroker.next_id = 300
    GuardianFakeBroker.sold_refs = []
    GuardianFakeBroker.unrealized = -0.10
    GuardianFakeBroker.valid_to_sell = True
    monkeypatch.setattr(server, "live_broker_from_settings", lambda settings: GuardianFakeBroker())
    client.post(
        "/api/config",
        json={
            "live_trading_enabled": True,
            "live_trade_stake": 1.0,
            "active_exit_enabled": True,
            "reversal_exit_enabled": True,
            "stop_and_reverse_enabled": True,
            "max_flips_per_day": 2,
        },
    )
    client.post("/api/auto/start", json={"mode": "live"})
    # Seed an open trade on the OPPOSITE side of the replay signal
    state = server.load_state()
    state["auto_trader"]["pending_live"] = [
        {"ref": "300", "symbol": "frxEURUSD", "side": opposite, "stake": 1.0, "opened_at": autotrader.iso(NOW)}
    ]
    server.save_state(state)

    auto = server.auto_trade_tick(now=NOW + timedelta(minutes=1))
    assert GuardianFakeBroker.sold_refs == ["300"]
    assert auto["flips_today"] == 1
    assert len(auto["pending_live"]) == 1 and auto["pending_live"][0]["side"] == decision


def test_anchor_and_scalp_exit_rules():
    settings = {
        "active_exit_enabled": True,
        "early_take_profit_pct": 55.0,
        "scalp_take_profit_pct": 30.0,
        "spike_grab_enabled": True,
        "spike_grab_min_profit_pct": 25.0,
        "trailing_profit_enabled": True,
        "trailing_arm_pct": 40.0,
        "trailing_pullback_pct": 12.0,
    }
    stretched = {"decision": "BUY", "candle_quality": "stretched", "distance_to_band": 0.9}
    # Anchor skips small spike grab at +30% so it can ride the bigger trend
    anchor = {"symbol": "frxXAUUSD", "side": "BUY", "stake": 1.0, "role": "anchor"}
    assert autotrader.evaluate_early_exit(anchor, {"is_valid_to_sell": True, "unrealized_profit": 0.30}, stretched, settings) is None
    # Scalp banks profit immediately at its quicker 30% scalp TP
    scalp = {"symbol": "frxXAUUSD", "side": "BUY", "stake": 1.0, "role": "scalp"}
    reason = autotrader.evaluate_early_exit(scalp, {"is_valid_to_sell": True, "unrealized_profit": 0.30}, stretched, settings)
    assert reason and "Scalp take-profit" in reason


def test_mtf_confirmation_blocks_counter_trend_entries():
    snap = {
        "symbol": "frxXAUUSD",
        "asset_class": "FOREX",
        "price": 2650.0,
        "ema_fast": 2648.0,
        "ema_slow": 2640.0,
        "adx": 30.0,
        "rsi": 58.0,
        "atr": 4.0,
        "atr_ratio": 1.1,
        "price_vs_vwap": "above",
        "candle_quality": "clean",
        "distance_to_band": 0.4,
        "htf_trend": "SELL",
    }
    # Without MTF confirm -> BUY
    assert server.evaluate_snapshot(snap, {"risk_profile": "balanced", "mtf_confirm_enabled": False})["decision"] == "BUY"
    # With MTF confirm enabled and HTF = SELL -> blocked to HOLD
    blocked = server.evaluate_snapshot(snap, {"risk_profile": "balanced", "mtf_confirm_enabled": True})
    assert blocked["decision"] == "HOLD" and "higher-timeframe" in blocked["reason"]
    # Aligned HTF = BUY -> allowed
    aligned = server.evaluate_snapshot({**snap, "htf_trend": "BUY"}, {"risk_profile": "balanced", "mtf_confirm_enabled": True})
    assert aligned["decision"] == "BUY"


def test_clamp_duration_before_market_close():
    # 19:00 UTC (21:00 SAST) -> 120m until 21:00 UTC close, minus 10m buffer = 110m available
    now_eve = datetime(2026, 11, 20, 19, 0, tzinfo=timezone.utc)
    cfg = {"auto_clamp_duration_enabled": True, "market_close_hour_utc": 21}
    dur, unit, clamped = autotrader.clamp_duration_before_close(5, "h", now_eve, cfg)
    assert clamped is True and unit == "m" and dur == 110

    # 10:00 UTC -> 11h remaining, 5h fits with no clamp
    now_day = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)
    dur2, unit2, clamped2 = autotrader.clamp_duration_before_close(5, "h", now_day, cfg)
    assert clamped2 is False and unit2 == "h" and dur2 == 5


def test_guardian_backtest_simulation(client):
    resp = client.post(
        "/api/backtests/run",
        json={"payout_pct": 72, "candle_count": 1000, "horizon_bars": 10, "use_guardian": True},
    )
    assert resp.status_code == 200
    bt = server.load_state()["last_backtest"]["candle_backtest"]
    assert bt["use_guardian"] is True
    result = bt["results"][0]
    assert result["trades"] > 0
    assert result["guardian_summary"]["enabled"] is True
    assert sum(result["guardian_summary"]["exit_reasons"].values()) == result["trades"]


def test_sync_open_live_positions_recovers_after_wipe(client, monkeypatch):
    class SyncFakeBroker(GuardianFakeBroker):
        def open_contracts(self):
            return [
                {"ref": "9991", "symbol": "frxXAUUSD", "side": "SELL", "stake": 0.5, "opened_at": autotrader.iso(NOW), "position": None}
            ]

    GuardianFakeBroker.unrealized = 0.24
    GuardianFakeBroker.valid_to_sell = True
    monkeypatch.setattr(server, "live_broker_from_settings", lambda settings: SyncFakeBroker())
    resp = client.post("/api/live-positions/sync")
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload["added"] == 1
    pending = payload["auto_trader"]["pending_live"]
    assert len(pending) == 1 and pending[0]["ref"] == "9991"
    assert pending[0]["unrealized_profit"] == 0.24
    assert pending[0]["is_valid_to_sell"] is True


def test_public_signals_include_three_tps_sls_and_mt5_entries(client):
    assert client.post("/api/scan").status_code == 200
    resp = client.get("/api/public/signals")
    assert resp.status_code == 200
    sigs = resp.get_json()["signals"]
    assert len(sigs) >= 1
    sig = sigs[0]
    assert set(sig["take_profits"].keys()) == {"tp1", "tp2", "tp3"}
    assert set(sig["stop_losses"].keys()) == {"sl1", "sl2", "sl3"}
    assert len(sig["mt5_entries"]) == 3
    if sig["decision"] == "BUY":
        assert sig["take_profits"]["tp1"] < sig["take_profits"]["tp2"] < sig["take_profits"]["tp3"]
        assert sig["stop_losses"]["sl1"] > sig["stop_losses"]["sl2"] > sig["stop_losses"]["sl3"]
        assert sig["mt5_entries"][0]["entry"] > sig["mt5_entries"][1]["entry"] > sig["mt5_entries"][2]["entry"]
    else:
        assert sig["take_profits"]["tp1"] > sig["take_profits"]["tp2"] > sig["take_profits"]["tp3"]
        assert sig["stop_losses"]["sl1"] < sig["stop_losses"]["sl2"] < sig["stop_losses"]["sl3"]
        assert sig["mt5_entries"][0]["entry"] < sig["mt5_entries"][1]["entry"] < sig["mt5_entries"][2]["entry"]


def test_deriv_multiplier_proposal_omits_duration_and_sets_multiplier():
    from app.deriv_service import DerivCommunityClient

    sent = []
    client = DerivCommunityClient(app_id="1089", token="fake")
    client.send = lambda payload, **kw: (sent.append(payload), {"proposal": {"id": "p1", "ask_price": 1.0}})[1]
    client.propose(symbol="frxXAUUSD", contract_type="MULTUP", amount=1.0, currency="USD", multiplier=200)
    assert len(sent) == 1
    assert sent[0]["contract_type"] == "MULTUP"
    assert sent[0]["multiplier"] == 200
    assert "duration" not in sent[0] and "duration_unit" not in sent[0]
    assert "limit_order" not in sent[0]


def test_deriv_multiplier_proposal_sends_limit_order_and_falls_back():
    from app.deriv_service import DerivCommunityClient, DerivServiceError

    sent = []
    client = DerivCommunityClient(app_id="1089", token="fake")
    client.send = lambda payload, **kw: (sent.append(payload), {"proposal": {"id": "p2", "ask_price": 1.0}})[1]
    client.propose(
        symbol="frxXAUUSD",
        contract_type="MULTDOWN",
        amount=1.0,
        currency="USD",
        multiplier=100,
        stop_loss=0.4,
        take_profit=2.0,
    )
    assert sent[0]["limit_order"] == {"stop_loss": 0.4, "take_profit": 2.0}

    # If Deriv rejects limit_order validation (e.g. minimum stop_loss on a tiny stake), retry cleanly without limit_order
    attempts = []

    def send_reject_sl(payload, **kw):
        attempts.append(payload)
        if "limit_order" in payload:
            raise DerivServiceError("Invalid stop_loss in limit_order.")
        return {"proposal": {"id": "p3", "ask_price": 1.0}}

    client.send = send_reject_sl
    prop = client.propose(
        symbol="frxXAUUSD",
        contract_type="MULTUP",
        amount=1.0,
        currency="USD",
        multiplier=100,
        stop_loss=0.4,
    )
    assert prop["id"] == "p3"
    assert len(attempts) == 2
    assert "limit_order" in attempts[0] and "limit_order" not in attempts[1]


def test_deriv_broker_multiplier_attaches_server_stop_loss_from_settings():
    from app.brokers import DerivBroker

    broker = DerivBroker(
        {
            "deriv_app_id": "1089",
            "deriv_token": "fake",
            "deriv_contract_mode": "multiplier",
            "deriv_multiplier": 100,
            "active_exit_enabled": True,
            "early_stop_loss_pct": 40,
            "early_take_profit_pct": 0,
        }
    )
    broker.account = {"account_id": "DOT1", "balance": 100.0, "currency": "USD"}
    captured = {}

    def fake_propose(**kwargs):
        captured.update(kwargs)
        return {"id": "prop-1", "ask_price": 1.0}

    broker.client.propose = fake_propose
    broker.client.buy = lambda pid, price: {"contract_id": 777, "buy_price": 1.0, "balance_after": 99.0}
    broker.client.refresh_account_snapshot = lambda **kw: {"account_id": "DOT1", "balance": 99.0, "currency": "USD"}

    trade = broker.open_trade(symbol="frxXAUUSD", side="SELL", amount=1.0)
    assert captured["contract_type"] == "MULTDOWN"
    assert captured["stop_loss"] == 0.4
    assert captured["take_profit"] is None
    assert trade["stop_loss"] == 0.4


def test_resolve_live_stake_enforces_multiplier_minimum_floor():
    mult_dyn = {
        "broker_provider": "deriv",
        "deriv_contract_mode": "multiplier",
        "live_trade_stake": 0.5,
        "dynamic_stake_enabled": True,
        "dynamic_stake_pct": 2.0,
        "dynamic_stake_min": 0.50,
        "dynamic_stake_max": 5.0,
    }
    assert autotrader.resolve_live_stake(mult_dyn, 3.68) == 1.0
    assert autotrader.resolve_live_stake({**mult_dyn, "dynamic_stake_enabled": False}, 3.68) == 1.0
    assert autotrader.resolve_live_stake(mult_dyn, 100.0) == 2.0


def test_live_loop_halts_on_insufficient_balance_without_spam(client, monkeypatch):
    from app.brokers import BrokerError

    calls = {"open": 0}

    class InsufficientBroker(FakeBroker):
        def open_trade(self, *, symbol, side, amount, **options):
            calls["open"] += 1
            raise BrokerError("Your account balance is insufficient to buy this contract.")

    monkeypatch.setattr(server, "live_broker_from_settings", lambda settings: InsufficientBroker())
    client.post(
        "/api/config",
        json={
            "live_trading_enabled": True,
            "live_trade_stake": 1.10,
            "deriv_contract_mode": "multiplier",
            "deriv_multiplier": 100,
        },
    )
    assert client.post("/api/auto/start", json={"mode": "live"}).status_code == 200
    auto1 = server.auto_trade_tick(now=NOW)
    assert calls["open"] == 1
    assert "insufficient" in auto1["halted_reason"].lower()

    # Next tick must stay halted and NOT spam open_trade again
    auto2 = server.auto_trade_tick(now=NOW + timedelta(minutes=1))
    assert calls["open"] == 1
    assert "insufficient" in auto2["halted_reason"].lower()

    history = server.load_state()["trade_history"]
    err_events = [row for row in history if row["type"] == "AUTO_ERROR"]
    assert len(err_events) == 1
    assert "100x Multiplier" in err_events[0]["note"]
    assert "minutes" not in err_events[0]["note"]
    assert any(row["type"] == "AUTO_HALT" for row in history)

    # Restarting auto-trader clears halted_reason
    restarted = client.post("/api/auto/start", json={"mode": "live"}).get_json()["auto_trader"]
    assert restarted["halted_reason"] == ""


def test_live_loop_prechecks_known_balance_before_calling_broker(client, monkeypatch):
    calls = {"open": 0}

    class CountingBroker(FakeBroker):
        def open_trade(self, *, symbol, side, amount, **options):
            calls["open"] += 1
            return super().open_trade(symbol=symbol, side=side, amount=amount, **options)

    monkeypatch.setattr(server, "live_broker_from_settings", lambda settings: CountingBroker())
    monkeypatch.setattr(server, "_current_live_balance", lambda state: 0.38)
    client.post(
        "/api/config",
        json={
            "live_trading_enabled": True,
            "live_trade_stake": 1.0,
            "deriv_contract_mode": "multiplier",
        },
    )
    assert client.post("/api/auto/start", json={"mode": "live"}).status_code == 200
    auto = server.auto_trade_tick(now=NOW)
    assert calls["open"] == 0
    assert "Insufficient balance (0.38 < 1.00 stake)" in auto["halted_reason"]


def test_today_results_counts_live_settled_even_past_20_history_entries():
    now_utc = datetime(2026, 11, 26, 8, 30, tzinfo=timezone.utc)  # 10:30 SAST
    state = server.deepcopy(server.DEFAULT_STATE)
    # 25 error rows after the live settled trades (would previously push them out of trade_history[:20])
    history = [
        {"timestamp": "2026-11-26T07:10:00Z", "type": "AUTO_ERROR", "symbol": "frxXAUUSD", "side": "SELL", "exposure": 1.1, "note": "rejected"}
        for _ in range(25)
    ]
    history.extend(
        [
            {"timestamp": "2026-11-26T02:41:49Z", "type": "LIVE_SETTLED", "symbol": "frxXAUUSD", "side": "SELL", "exposure": 1.1, "note": "Contract 3919986799 settled -1.10."},
            {"timestamp": "2026-11-26T05:15:00Z", "type": "LIVE_SETTLED", "symbol": "frxXAUUSD", "side": "BUY", "exposure": 1.0, "note": "Contract 3919986800 closed early (Trailing profit lock) for +0.65."},
            {"timestamp": "2026-11-26T06:00:00Z", "type": "LIVE_SETTLED", "symbol": "frxAUDUSD", "side": "BUY", "exposure": 1.0, "note": "Contract 3919986801 closed early manually +0.25."},
            # Previous day in SAST (2026-11-25 23:30 SAST = 21:30 UTC) — must NOT be counted
            {"timestamp": "2026-11-25T21:30:00Z", "type": "LIVE_SETTLED", "symbol": "frxXAUUSD", "side": "SELL", "exposure": 0.5, "note": "Contract 111 settled +0.37."},
        ]
    )
    state["trade_history"] = history
    today = server.compute_today_results(state, broker_sync={}, now=now_utc)
    assert today["date_sast"] == "2026-11-26"
    assert today["closed"] == 3
    assert today["live_closed"] == 3
    assert today["wins"] == 2
    assert today["losses"] == 1
    assert today["gained"] == 0.90
    assert today["lost"] == 1.10
    assert today["net"] == -0.20


def test_today_results_uses_deriv_profit_table_when_synced():
    from app.deriv_service import normalize_profit_table_rows

    now_utc = datetime(2026, 11, 26, 8, 30, tzinfo=timezone.utc)  # 10:30 SAST
    today_epoch_win = int(datetime(2026, 11, 26, 6, 0, tzinfo=timezone.utc).timestamp())
    today_epoch_loss = int(datetime(2026, 11, 26, 2, 41, tzinfo=timezone.utc).timestamp())
    yesterday_epoch = int(datetime(2026, 11, 25, 20, 0, tzinfo=timezone.utc).timestamp())

    rows = normalize_profit_table_rows(
        [
            {"contract_id": 1001, "buy_price": 1.0, "sell_price": 1.85, "sell_time": today_epoch_win, "shortcode": "MULTUP_FRXXAUUSD_1_100"},
            {"contract_id": 1002, "buy_price": 1.1, "sell_price": 0.0, "sell_time": today_epoch_loss, "shortcode": "MULTDOWN_FRXXAUUSD_1.1_100"},
            {"contract_id": 1000, "buy_price": 0.5, "sell_price": 0.87, "sell_time": yesterday_epoch, "shortcode": "CALL_FRXXAUUSD_0.5"},
        ],
        account_id="ROT92913033",
        account_type="real",
        currency="USD",
    )
    broker_sync = {
        "profit_table_synced": True,
        "account_mode_mismatch": False,
        "account_id": "ROT92913033",
        "account_type": "real",
        "currency": "USD",
        "recent_closed_trades": rows,
    }
    state = server.deepcopy(server.DEFAULT_STATE)
    today = server.compute_today_results(state, broker_sync=broker_sync, now=now_utc)
    assert today["source"] == "deriv_live"
    assert today["account_id"] == "ROT92913033"
    assert today["closed"] == 2
    assert today["wins"] == 1
    assert today["losses"] == 1
    assert today["gained"] == 0.85
    assert today["lost"] == 1.10
    assert today["net"] == -0.25


def test_multiplier_backtest_and_comparison_matrix(client):
    resp = client.post(
        "/api/backtests/run",
        json={
            "contract_mode": "multiplier",
            "multiplier": 100,
            "stake": 1.0,
            "horizon_bars": 12,
            "candle_count": 500,
            "compare_multipliers": True,
        },
    )
    assert resp.status_code == 200
    bt = server.load_state()["last_backtest"]["candle_backtest"]
    assert bt["contract_mode"] == "multiplier"
    assert len(bt["results"]) >= 1
    ms = bt["results"][0]["multiplier_summary"]
    assert ms["multiplier"] == 100
    assert "profit_factor" in ms and "recommended_min_balance" in ms
    assert ms["verdict"] in {"strong", "borderline", "not_ready"}
    assert len(bt["multiplier_comparison"]) == 3
    assert [row["multiplier"] for row in bt["multiplier_comparison"]] == [50, 100, 200]
    assert bt["recommended_multiplier"] in {50, 100, 200}


def test_watch_only_symbols_appear_in_suggestions_but_never_auto_trade():
    market = [
        {"symbol": "frxUSDZAR", "decision": "BUY", "auto_trade": False},
        {"symbol": "frxXAUUSD", "decision": "SELL", "auto_trade": True},
    ]
    picks = autotrader.pick_entries(market, [], {"trade_direction": "both", "max_open_positions": 4}, 0)
    assert [p["symbol"] for p in picks] == ["frxXAUUSD"]
    assert server.mt5_symbol_name("frxUSDZAR") == "USDZAR"
    assert server.mt5_symbol_name("frxXAUUSD") == "XAUUSD"


def test_smart_guardian_breakeven_structure_flatten_and_ratchet():
    settings = {
        "deriv_contract_mode": "multiplier",
        "active_exit_enabled": True,
        "early_take_profit_pct": 0,
        "early_stop_loss_pct": 40,
        "breakeven_arm_pct": 20,
        "trailing_profit_enabled": False,
        "spike_grab_enabled": False,
        "reversal_exit_enabled": False,
        "structure_exit_enabled": True,
        "auto_flatten_before_close_enabled": True,
        "market_close_hour_utc": 21,
    }
    # 1. Peak hits +25% -> server SL tightens to 0.01 (never widens)
    item = {"symbol": "frxXAUUSD", "side": "BUY", "stake": 1.0, "server_stop_loss": 0.40}
    status_up = {"is_valid_to_sell": True, "unrealized_profit": 0.25}
    assert autotrader.evaluate_early_exit(item, status_up, None, settings, now=NOW) is None
    assert autotrader.recommended_server_stop_loss(item, settings) == 0.01
    item["server_stop_loss"] = 0.01
    assert autotrader.recommended_server_stop_loss(item, settings) is None

    # 2. Pulls back to 0.0 -> break-even lock triggers
    reason_be = autotrader.evaluate_early_exit(item, {"is_valid_to_sell": True, "unrealized_profit": 0.0}, None, settings, now=NOW)
    assert reason_be and "Break-even lock" in reason_be

    # 3. Structure-break early cut vs healthy pullback
    loser = {"symbol": "frxXAUUSD", "side": "BUY", "stake": 1.0}
    intact_sig = {"ema_fast": 3640, "ema_slow": 3630, "price_vs_vwap": "above"}
    broken_sig = {"ema_fast": 3620, "ema_slow": 3630, "price_vs_vwap": "below"}
    assert autotrader.evaluate_early_exit(loser, {"is_valid_to_sell": True, "unrealized_profit": -0.20}, intact_sig, settings, now=NOW) is None
    reason_sb = autotrader.evaluate_early_exit(loser, {"is_valid_to_sell": True, "unrealized_profit": -0.20}, broken_sig, settings, now=NOW)
    assert reason_sb and "Trend structure broken" in reason_sb

    # 4. End-of-session auto-flatten at 20:55 UTC
    near_close = datetime(2026, 11, 26, 20, 55, tzinfo=timezone.utc)
    reason_flat = autotrader.evaluate_early_exit(loser, {"is_valid_to_sell": True, "unrealized_profit": 0.05}, intact_sig, settings, now=near_close)
    assert reason_flat and "auto-flatten" in reason_flat

    # 5. Daily profit ratchet + per-symbol post-loss cooldown
    auto = autotrader.default_auto_state()
    r_settings = {
        "daily_profit_ratchet_enabled": True,
        "daily_profit_ratchet_arm": 4.0,
        "daily_profit_ratchet_keep_pct": 50.0,
        "symbol_loss_cooldown_minutes": 15,
    }
    autotrader.record_close(auto, r_settings, symbol="frxXAUUSD", side="BUY", pnl=4.0, now=NOW, mode="live")
    assert autotrader.limit_breached(auto, r_settings) == ""
    autotrader.record_close(auto, r_settings, symbol="frxXAUUSD", side="BUY", pnl=-2.0, now=NOW, mode="live")
    assert "Daily profit ratchet" in autotrader.limit_breached(auto, r_settings)
    assert "frxXAUUSD" in auto["symbol_loss_cooldown_until"]


def test_analytics_endpoint_returns_symbol_and_hour_metrics(client):
    resp = client.get("/api/analytics")
    assert resp.status_code == 200
    body = resp.get_json()
    assert "analytics" in body and "today_results" in body
    assert isinstance(body["analytics"]["by_symbol"], list)
    assert isinstance(body["analytics"]["by_hour_sast"], list)

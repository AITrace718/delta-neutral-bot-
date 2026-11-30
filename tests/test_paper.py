import pytest

from delta_bot.config import Config
from delta_bot.executors import ExchangeError, PaperExecutor, parse_order_response
from delta_bot.markets import build_markets

from .fakes import FakeClock, FakeInfo


def _setup(capital=1000.0):
    clock = FakeClock()
    fi = FakeInfo.default(clock)
    cfg = Config(capital_usd=capital).validate()
    ex = PaperExecutor(cfg, fi, clock())
    ms = build_markets(fi.meta_and_ctxs(), fi.spot_meta_and_ctxs(), cfg.coins)
    ex.on_tick(ms, clock())
    return clock, fi, cfg, ex, ms


def _refresh(fi, cfg, ex, clock):
    ms = build_markets(fi.meta_and_ctxs(), fi.spot_meta_and_ctxs(), cfg.coins)
    ex.on_tick(ms, clock())
    return ms


def test_deposit_starts_in_perps():
    *_, ex, ms = _setup()
    a = ex.account()
    assert a.perp_value == 1000 and a.usdc_spot == 0 and a.perp_withdrawable == 1000


def test_spot_buy_charges_fee_in_received_token():
    clock, fi, cfg, ex, ms = _setup()
    ex.transfer_usdc(500, to_perp=False)
    m = ms["HYPE"]
    f = ex.spot_order(m, True, 10, 41)
    assert f.filled == pytest.approx(10)
    assert ex.tokens["HYPE"] == pytest.approx(10 * (1 - cfg.spot_taker_fee))
    assert ex.usdc_spot == pytest.approx(500 - 10 * f.avg_px)


def test_ioc_respects_limit_price():
    clock, fi, cfg, ex, ms = _setup()
    ex.transfer_usdc(500, to_perp=False)
    f = ex.spot_order(ms["HYPE"], True, 1, 39.0)   # límite por debajo del ask: nada
    assert f.filled == 0 and ex.usdc_spot == 500


def test_insufficient_balances_raise():
    clock, fi, cfg, ex, ms = _setup()
    with pytest.raises(ExchangeError):
        ex.spot_order(ms["HYPE"], True, 10, 41)          # sin USDC en spot
    with pytest.raises(ExchangeError):
        ex.spot_order(ms["HYPE"], False, 1, 39)          # sin HYPE
    with pytest.raises(ExchangeError):
        ex.transfer_usdc(2000, to_perp=False)            # más de lo que hay
    with pytest.raises(ExchangeError):
        ex.perp_order(ms["HYPE"], True, 1, 41, reduce_only=True)   # nada que reducir


def test_margin_is_enforced():
    clock, fi, cfg, ex, ms = _setup(capital=100)
    # 2x: 100 USD de margen permiten ~200 USD de nocional, no 400
    with pytest.raises(ExchangeError):
        ex.perp_order(ms["HYPE"], False, 10, 39)
    ex.perp_order(ms["HYPE"], False, 4, 39)
    assert ex.positions["HYPE"]["szi"] == pytest.approx(-4)


def test_short_receives_positive_funding_each_hour():
    clock, fi, cfg, ex, ms = _setup()
    ex.perp_order(ms["HYPE"], False, 10, 39)
    before = ex.usdc_perp
    clock.advance_hours(1)
    _refresh(fi, cfg, ex, clock)
    expected = 10 * 40.0 * 0.00004
    assert ex.usdc_perp - before == pytest.approx(expected)
    # misma hora: no se cobra dos veces
    _refresh(fi, cfg, ex, clock)
    assert ex.usdc_perp - before == pytest.approx(expected)
    # tres horas de golpe (bot apagado)
    clock.advance_hours(3)
    _refresh(fi, cfg, ex, clock)
    assert ex.usdc_perp - before == pytest.approx(4 * expected)


def test_short_pnl_and_reduce_only():
    clock, fi, cfg, ex, ms = _setup()
    f = ex.perp_order(ms["HYPE"], False, 10, 39)
    entry = f.avg_px
    fi.set_price("HYPE", 44.0)
    ms = _refresh(fi, cfg, ex, clock)
    a = ex.account()
    assert a.positions["HYPE"].upnl == pytest.approx(-10 * (44.0 - entry))
    cash = ex.usdc_perp
    g = ex.perp_order(ms["HYPE"], True, 50, 46, reduce_only=True)   # pide 50, solo hay 10
    assert g.filled == pytest.approx(10)
    assert "HYPE" not in ex.positions
    assert ex.usdc_perp == pytest.approx(cash - 10 * (g.avg_px - entry) - 10 * g.avg_px * cfg.perp_taker_fee)


def test_liquidation_price_matches_simulated_liquidation():
    clock, fi, cfg, ex, ms = _setup(capital=300)
    ex.perp_order(ms["HYPE"], False, 10, 39)      # 400 USD de short con 300 de margen
    liq = ex.account().positions["HYPE"].liq_px
    assert liq > 40
    fi.set_price("HYPE", liq * 0.99)
    _refresh(fi, cfg, ex, clock)
    assert ex.liquidations == 0 and "HYPE" in ex.positions
    fi.set_price("HYPE", liq * 1.01)
    _refresh(fi, cfg, ex, clock)
    assert ex.liquidations == 1 and not ex.positions


def test_state_roundtrip():
    clock, fi, cfg, ex, ms = _setup()
    ex.transfer_usdc(300, to_perp=False)
    ex.spot_order(ms["HYPE"], True, 5, 41)
    ex.perp_order(ms["HYPE"], False, 5, 39)
    ex2 = PaperExecutor(cfg, fi, clock(), ex.to_dict())
    ex2.on_tick(ms, clock())
    assert ex2.to_dict() == ex.to_dict()


class TestLiveResponseParsing:
    def test_filled(self):
        r = {"status": "ok", "response": {"type": "order", "data": {"statuses": [
            {"filled": {"totalSz": "0.02", "avgPx": "1891.4", "oid": 1}}]}}}
        f = parse_order_response(r)
        assert f.filled == 0.02 and f.avg_px == 1891.4

    def test_ioc_no_match_is_zero_fill(self):
        r = {"status": "ok", "response": {"type": "order", "data": {"statuses": [
            {"error": "Order could not immediately match against any resting orders. asset=0"}]}}}
        assert parse_order_response(r).filled == 0

    def test_real_errors_raise(self):
        r = {"status": "ok", "response": {"type": "order", "data": {"statuses": [
            {"error": "Insufficient margin to place order. asset=0"}]}}}
        with pytest.raises(ExchangeError):
            parse_order_response(r)
        with pytest.raises(ExchangeError):
            parse_order_response({"status": "err", "response": "User or API Wallet does not exist."})

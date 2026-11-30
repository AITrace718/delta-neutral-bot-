import pytest

from delta_bot.config import Config
from delta_bot.markets import build_markets
from delta_bot.strategy import (
    FundingStats, capital_split, compute_funding_stats, evaluate_entry, notional_for_budget,
    round_trip_cost, should_exit,
)

from .fakes import FakeClock, FakeInfo


def _setup(funding=0.00004, **cfg_kw):
    clock = FakeClock()
    fi = FakeInfo.default(clock, funding=funding)
    cfg = Config(**cfg_kw).validate()
    ms = build_markets(fi.meta_and_ctxs(), fi.spot_meta_and_ctxs(), cfg.coins)
    return clock, fi, cfg, ms


def _eval(clock, fi, cfg, m, stats=None, notional=650):
    stats = stats or compute_funding_stats(fi.funding_history(m.coin, 0), m.funding_hourly)
    return evaluate_entry(m, stats, fi.l2_book(m.spot_pair), fi.l2_book(m.coin), notional, cfg, clock())


def test_stats_are_chronological_and_conservative():
    hist = [{"fundingRate": str(r), "time": t} for t, r in [(3, 0.3), (1, 0.1), (2, 0.2)]]
    s = compute_funding_stats(hist, current=0.05)
    assert s.recent == [0.1, 0.2, 0.3]
    assert s.avg_24h == pytest.approx(0.2)
    assert s.conservative_hourly == 0.05   # no se persigue un pico


def test_sizing_adds_up_to_budget():
    cfg = Config().validate()
    n = notional_for_budget(cfg, 1000)
    spot_need, perp_need = capital_split(cfg, n)
    assert spot_need + perp_need == pytest.approx(1000)
    assert perp_need >= n / cfg.perp_leverage


def test_round_trip_cost():
    cfg = Config().validate()
    assert round_trip_cost(cfg, 0, 0) == pytest.approx(2 * (0.0007 + 0.00045))


def test_good_opportunity_is_accepted():
    clock, fi, cfg, ms = _setup()
    ev = _eval(clock, fi, cfg, ms["HYPE"])
    assert ev.ok, ev.reasons
    assert ev.est_apr == pytest.approx(0.00004 * 8760)
    assert ev.breakeven_hours < cfg.max_breakeven_hours
    assert ev.capital_apr == pytest.approx(ev.est_apr * 2 / 3)


def test_low_funding_rejected():
    clock, fi, cfg, ms = _setup()
    ev = _eval(clock, fi, cfg, ms["BTC"])   # BTC paga la cuarta parte: ~8,8% anual
    assert not ev.ok
    assert any("funding estimado" in r for r in ev.reasons)


def test_spike_is_not_chased():
    clock, fi, cfg, ms = _setup(funding=0.000001)
    m = ms["HYPE"]
    m.funding_hourly = 0.001   # pico puntual enorme; la media de 24 h sigue baja
    ev = _eval(clock, fi, cfg, m)
    assert not ev.ok


def test_negative_week_rejected():
    clock, fi, cfg, ms = _setup()
    fi.history["HYPE"] = [-0.0001] * 144 + [0.0001] * 24
    ev = _eval(clock, fi, cfg, ms["HYPE"])
    assert any("7 días" in r for r in ev.reasons)


def test_thin_liquidity_and_stale_books_rejected():
    clock, fi, cfg, ms = _setup()
    fi.level_usd = 50          # libro muy fino
    ev = _eval(clock, fi, cfg, ms["HYPE"])
    assert any("deslizamiento" in r for r in ev.reasons)

    clock, fi, cfg, ms = _setup()
    m = ms["HYPE"]
    stats = compute_funding_stats(fi.funding_history("HYPE", 0), m.funding_hourly)
    spot_book, perp_book = fi.l2_book(m.spot_pair), fi.l2_book(m.coin)
    ev = evaluate_entry(m, stats, spot_book, perp_book, 650, cfg, clock() + 600)
    assert any("desactualizado" in r for r in ev.reasons)


def test_basis_and_volume_filters():
    clock, fi, cfg, ms = _setup()
    m = ms["HYPE"]
    m.spot_mid *= 0.98
    m.spot_volume_usd = 1000
    ev = _eval(clock, fi, cfg, m)
    assert any("separados" in r for r in ev.reasons)
    assert any("volumen" in r for r in ev.reasons)


def test_slow_breakeven_rejected():
    clock, fi, cfg, ms = _setup(max_breakeven_hours=24)
    ev = _eval(clock, fi, cfg, ms["HYPE"])
    assert any("cubrir comisiones" in r for r in ev.reasons)


class TestExit:
    def setup_method(self):
        self.clock, self.fi, self.cfg, ms = _setup()
        self.m = ms["HYPE"]
        self.now = self.clock()

    def stats(self, recent, current):
        return FundingStats(current, sum(recent[-24:]) / len(recent[-24:]),
                            sum(recent) / len(recent), recent, len(recent))

    def test_hold_while_funding_is_good(self):
        s = self.stats([0.00004] * 48, 0.00004)
        assert should_exit(self.now - 48 * 3600, s, self.m, self.cfg, self.now) is None

    def test_exit_after_consecutive_negative_hours(self):
        s = self.stats([0.00004] * 45 + [-0.00001] * 3, -0.00001)
        # incluso recién abierta: pagar funding no se tolera
        assert "negativo" in should_exit(self.now - 3600, s, self.m, self.cfg, self.now)

    def test_low_funding_waits_for_min_hold(self):
        s = self.stats([0.00004] * 42 + [0.000001] * 6, 0.000001)
        assert should_exit(self.now - 3600, s, self.m, self.cfg, self.now) is None
        assert "bajo" in should_exit(self.now - 30 * 3600, s, self.m, self.cfg, self.now)

    def test_depeg_forces_exit(self):
        self.m.spot_mid = self.m.mark_px * 0.95
        s = self.stats([0.00004] * 48, 0.00004)
        assert "depeg" in should_exit(self.now - 3600, s, self.m, self.cfg, self.now)

    def test_rotation_needs_big_gain(self):
        s = self.stats([0.00004] * 48, 0.00004)   # ~35% anual
        held = self.now - 30 * 3600
        assert should_exit(held, s, self.m, self.cfg, self.now, best_alt_apr=0.45) is None
        assert "rotación" in should_exit(held, s, self.m, self.cfg, self.now, best_alt_apr=0.80)

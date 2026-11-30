import math

import pytest

from delta_bot.markets import (
    book_mid, build_markets, round_price, round_size_down, round_size_up, slippage_vs_mid,
    vwap_for_notional,
)

from .fakes import FakeClock, FakeInfo


class TestRounding:
    def test_five_significant_figures(self):
        assert round_price(1234.56, 2, False, is_buy=True) == 1234.5
        assert round_price(1234.56, 2, False, is_buy=False) == 1234.6

    def test_integer_prices_always_allowed(self):
        assert round_price(90123.456, 5, False, is_buy=True) == 90123
        assert round_price(123456.7, 0, False, is_buy=True) == 123456

    def test_max_decimals_perp_and_spot(self):
        # perp: 6 - szDecimals
        assert round_price(0.0012345, 0, False, is_buy=True) == 0.001234
        assert round_price(0.012345, 1, False, is_buy=True) == 0.01234
        # spot: 8 - szDecimals
        assert round_price(0.00012345, 1, True, is_buy=True) == 0.0001234

    def test_buy_never_above_and_sell_never_below(self):
        for px in (40.123456, 0.987654321, 91234.5678):
            assert round_price(px, 2, False, True) <= px
            assert round_price(px, 2, False, False) >= px

    def test_invalid_price(self):
        with pytest.raises(ValueError):
            round_price(0, 2, False, True)
        with pytest.raises(ValueError):
            round_price(float("nan"), 2, False, True)

    def test_size_rounding(self):
        assert round_size_down(1.23456, 2) == 1.23
        assert round_size_up(1.23001, 2) == 1.24
        assert round_size_down(-1, 2) == 0.0
        assert round_size_down(0.30000000000000004, 1) == 0.3


class TestBook:
    def setup_method(self):
        self.book = {"levels": [
            [{"px": "99", "sz": "1"}, {"px": "98", "sz": "1"}],
            [{"px": "101", "sz": "1"}, {"px": "102", "sz": "1"}],
        ]}

    def test_mid(self):
        assert book_mid(self.book) == 100

    def test_vwap_walks_levels(self):
        avg = vwap_for_notional(self.book, True, 101 + 51)   # todo el primer nivel + medio segundo
        assert 101 < avg < 102

    def test_insufficient_depth(self):
        assert vwap_for_notional(self.book, True, 10_000) is None
        assert slippage_vs_mid(self.book, True, 10_000) == math.inf
        assert slippage_vs_mid({"levels": [[], []]}, True, 10) == math.inf

    def test_slippage_sign(self):
        assert slippage_vs_mid(self.book, True, 50) == pytest.approx(0.01)
        assert slippage_vs_mid(self.book, False, 50) == pytest.approx(0.01)


class TestBuildMarkets:
    def test_joins_perp_with_spot_token(self):
        fi = FakeInfo.default(FakeClock())
        ms = build_markets(fi.meta_and_ctxs(), fi.spot_meta_and_ctxs(), {"HYPE": "HYPE", "BTC": "UBTC"})
        assert set(ms) == {"HYPE", "BTC"}
        btc = ms["BTC"]
        assert btc.spot_token == "UBTC" and btc.spot_pair == "@142" and btc.spot_asset == 10142
        assert btc.perp_sz_decimals == 5 and btc.max_leverage == 40
        assert btc.basis == pytest.approx(0)

    def test_missing_pairs_are_skipped(self):
        fi = FakeInfo.default(FakeClock())
        ms = build_markets(fi.meta_and_ctxs(), fi.spot_meta_and_ctxs(),
                           {"HYPE": "HYPE", "ETH": "UETH", "DOGE": "NOPE"})
        assert set(ms) == {"HYPE"}

    def test_wrong_mapping_shows_up_as_basis(self):
        fi = FakeInfo.default(FakeClock())
        # mapear BTC al token HYPE: el precio no cuadra y la base lo delata
        ms = build_markets(fi.meta_and_ctxs(), fi.spot_meta_and_ctxs(), {"BTC": "HYPE"})
        assert abs(ms["BTC"].basis) > 100

    def test_delisted_perp_is_ignored(self):
        fi = FakeInfo.default(FakeClock())
        meta = fi.meta_and_ctxs()
        meta[0]["universe"][0]["isDelisted"] = True   # HYPE
        ms = build_markets(meta, fi.spot_meta_and_ctxs(), {"HYPE": "HYPE", "BTC": "UBTC"})
        assert set(ms) == {"BTC"}

    def test_non_usdc_quote_is_ignored(self):
        fi = FakeInfo.default(FakeClock())
        spot = fi.spot_meta_and_ctxs()
        spot[0]["universe"][0]["tokens"] = [150, 197]   # HYPE/UBTC: no es contra USDC
        ms = build_markets(fi.meta_and_ctxs(), spot, {"HYPE": "HYPE"})
        assert ms == {}

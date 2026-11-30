"""Simulación larga con mercado hostil: el bot no debe liquidarse ni quedar descubierto."""
import random

import pytest

from delta_bot.bot import Bot
from delta_bot.config import Config
from delta_bot.executors import PaperExecutor
from delta_bot.hl_api import ApiError
from delta_bot.notify import Notifier
from delta_bot.state import StateStore

from .fakes import FakeClock, FakeInfo


@pytest.mark.parametrize("seed", range(8))
def test_thirty_days_of_chaos(tmp_path, seed):
    rng = random.Random(seed)
    clock = FakeClock()
    fi = FakeInfo.default(clock)
    cfg = Config(capital_usd=5000, max_positions=2, state_file=str(tmp_path / "s.json"),
                 max_drawdown_pct=0.10).validate()
    ex = PaperExecutor(cfg, fi, clock())
    bot = Bot(cfg, fi, ex, StateStore(cfg.state_file), Notifier(), clock=clock, workdir=tmp_path)

    real_book = fi.l2_book
    flaky = {"on": False}

    def maybe_failing_book(coin):
        if flaky["on"] and rng.random() < 0.2:
            raise ApiError("HTTP 502 en l2Book")
        return real_book(coin)

    fi.l2_book = maybe_failing_book
    px = {"HYPE": 40.0, "BTC": 90_000.0}
    regime = {"HYPE": 0.00005, "BTC": 0.00003}
    drift = 0.0015 if seed % 2 else 0.0   # semillas impares: subida fuerte y sostenida (~3x en 30 días)

    for hour in range(24 * 30):
        # régimen de funding: cambia de vez en cuando, a veces negativo
        for c in px:
            if rng.random() < 0.03:
                regime[c] = rng.choice([0.00008, 0.00004, 0.00001, -0.00003])
            px[c] *= 1 + drift + rng.gauss(0, 0.012) + (rng.choice([-0.12, 0.12]) if rng.random() < 0.01 else 0)
            fi.set_price(c, px[c])
            fi.set_funding(c, regime[c] + rng.gauss(0, 0.000005), hours_of_history=1)
        flaky["on"] = rng.random() < 0.1
        fi.level_usd = 100_000 if rng.random() > 0.05 else 300   # a veces el libro se vacía
        bot._fh_cache.clear()
        clock.advance_hours(1)
        bot.run(once=True)
        if bot.state.halted:
            break

        a = ex.account()
        for coin in bot.state.positions:
            m = bot.markets[coin]
            spot = a.spot.get(m.spot_token, 0.0)
            delta = (spot + a.szi(coin)) * m.mark_px
            notional = max(spot * m.spot_mid, 1)
            # tolerancia del bot + un ciclo de margen por fallos de libro simulados
            assert abs(delta) <= max(60, 0.05 * notional), (hour, coin, delta)

    assert ex.liquidations == 0
    eq = bot.equity(ex.account())
    assert eq > 5000 * 0.85, eq

"""Pruebas de extremo a extremo del bot contra el simulador."""
import json

import pytest

from delta_bot.bot import Bot, HaltedError, OrphanError
from delta_bot.config import Config
from delta_bot.executors import ExchangeError, Fill, PaperExecutor
from delta_bot.markets import MIN_ORDER_USD
from delta_bot.notify import Notifier
from delta_bot.state import StateStore

from .fakes import FakeClock, FakeInfo


def make_bot(tmp_path, funding=0.00004, capital=1000.0, paper_data=None, **cfg_kw):
    clock = FakeClock()
    fi = FakeInfo.default(clock, funding=funding)
    cfg = Config(capital_usd=capital, state_file=str(tmp_path / "state.json"),
                 equity_csv="equity.csv", **cfg_kw).validate()
    ex = PaperExecutor(cfg, fi, clock(), paper_data)
    store = StateStore(cfg.state_file)
    bot = Bot(cfg, fi, ex, store, Notifier(), clock=clock, workdir=tmp_path)
    return bot, fi, clock, ex


def delta_usd(bot, coin):
    m = bot.markets[coin]
    a = bot.ex.account()
    return (a.spot.get(m.spot_token, 0) + a.szi(coin)) * m.mark_px


def legs(bot, coin):
    m = bot.markets[coin]
    a = bot.ex.account()
    return a.spot.get(m.spot_token, 0), a.szi(coin)


def test_opens_best_market_delta_neutral(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    assert bot.tick() == "ok"
    assert list(bot.state.positions) == ["HYPE"]          # BTC paga poco y se descarta
    assert bot.state.positions["HYPE"]["status"] == "open"
    spot, szi = legs(bot, "HYPE")
    assert spot > 0 and szi < 0
    assert abs(delta_usd(bot, "HYPE")) < MIN_ORDER_USD * 1.5
    # usa casi todo el capital: ~2/3 en spot y ~1/3 de margen
    assert spot * 40 == pytest.approx(1000 * 0.97 * 2 / 3, rel=0.03)
    # el estado queda en disco
    saved = json.loads((tmp_path / "state.json").read_text())
    assert "HYPE" in saved["positions"] and saved["paper"]["tokens"]["HYPE"] > 0


def test_nothing_opens_when_funding_is_low(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path, funding=0.000005)
    bot.tick()
    assert bot.state.positions == {}
    assert ex.account().perp_value == pytest.approx(1000)   # no se ha gastado nada en comisiones


def test_collects_funding_and_grows(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    bot.tick()
    eq0 = bot.equity(ex.account())
    for _ in range(72):
        clock.advance_hours(1)
        bot.tick()
    eq = bot.equity(ex.account())
    assert ex.total_funding > 0
    assert eq > eq0                                       # en 72 h ya cubre comisiones de entrada
    assert "HYPE" in bot.state.positions                  # sigue abierta, funding bueno


def test_price_moves_do_not_change_equity_much(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    bot.tick()
    eq0 = bot.equity(ex.account())
    for px in (30.0, 50.0, 40.0):
        fi.set_price("HYPE", px)
        clock.t += 60
        bot.tick()
        assert bot.equity(ex.account()) == pytest.approx(eq0, rel=0.01)


def test_price_spike_triggers_margin_protection_not_liquidation(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    bot.tick()
    px = 40.0
    for _ in range(12):                                   # +5% por ciclo hasta +80%
        px *= 1.05
        fi.set_price("HYPE", px)
        clock.t += 60
        bot.tick()
        pos = ex.account().positions.get("HYPE")
        if pos:
            assert (pos.liq_px - px) / px > 0.10          # nunca se acerca a la liquidación
        assert abs(delta_usd(bot, "HYPE")) < 0.03 * 1000
    assert ex.liquidations == 0
    assert any("protegiendo el margen" in msg for _, msg in bot.notify.sent)


def test_negative_funding_closes_position(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    bot.tick()
    assert "HYPE" in bot.state.positions
    for _ in range(3):
        clock.advance_hours(1)
        fi.set_funding("HYPE", -0.00002, hours_of_history=1)
        bot._fh_cache.clear()
        bot.tick()
    assert "HYPE" not in bot.state.positions
    spot, szi = legs(bot, "HYPE")
    assert spot * 40 < MIN_ORDER_USD and szi == 0
    # todo vuelve a USDC salvo un resto de spot por debajo del lote mínimo
    a = ex.account()
    assert a.usdc_spot + a.perp_value == pytest.approx(bot.equity(a), abs=1.0)


def test_stop_file_closes_everything_and_halts(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    bot.tick()
    (tmp_path / "STOP").write_text("")
    clock.t += 60
    assert bot.tick() == "stopped"
    assert bot.state.positions == {} and bot.state.halted
    with pytest.raises(HaltedError):
        bot.tick()


def test_drawdown_halts(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path, max_drawdown_pct=0.02)
    bot.tick()
    # el spot se desengancha del perp: la cobertura deja de funcionar
    fi.spots["HYPE"].mid = 40 * 0.90
    clock.t += 60
    assert bot.tick() == "ok"                 # primer aviso: se confirma en el siguiente ciclo
    assert bot.state.positions and not bot.state.halted
    clock.t += 60
    assert bot.tick() == "halted"
    assert bot.state.halted and bot.state.positions == {}
    assert any("Drawdown" in msg for _, msg in bot.notify.sent)


def test_hedge_failure_unwinds_spot(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    real = ex.perp_order

    def short_never_fills(m, is_buy, sz, px, reduce_only=False):
        # el perp deja de ejecutar los shorts justo después de comprar el spot
        if not is_buy and not reduce_only:
            return Fill()
        return real(m, is_buy, sz, px, reduce_only)

    ex.perp_order = short_never_fills
    bot.tick()
    spot, szi = legs(bot, "HYPE")
    assert spot * 40 < MIN_ORDER_USD and szi == 0       # se vendió el spot: nada sin cubrir
    assert "HYPE" not in bot.state.positions
    assert any("no se pudo cubrir" in msg for _, msg in bot.notify.sent)


def test_margin_rejection_on_hedge_unwinds_spot(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    real = ex.perp_order

    def reject(m, is_buy, sz, px, reduce_only=False):
        if not is_buy and not reduce_only:
            raise ExchangeError("Insufficient margin to place order. asset=150")
        return real(m, is_buy, sz, px, reduce_only)

    ex.perp_order = reject
    bot.tick()
    spot, szi = legs(bot, "HYPE")
    assert spot * 40 < MIN_ORDER_USD and szi == 0


def test_close_all_manual_includes_untracked(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    bot.tick()
    bot.state.positions.clear()             # el estado se perdió, pero la cuenta tiene la posición
    bot.close_all("cierre manual", clock(), include_untracked=True)
    spot, szi = legs(bot, "HYPE")
    assert spot * 40 < MIN_ORDER_USD and szi == 0


def test_crash_mid_open_is_reconciled_on_restart(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    bot.load_markets()
    ex.on_tick(bot.markets, clock())
    # simula un proceso que murió tras comprar spot y antes de cubrir
    bot.state.positions["HYPE"] = {"status": "opening", "opened_at": clock(), "est_apr": 0.35,
                                   "notional": 400}
    ex.transfer_usdc(450, to_perp=False)
    ex.spot_order(bot.markets["HYPE"], True, 10, 41)
    bot._save()

    bot2, *_ = make_bot(tmp_path, paper_data=bot.state.paper)
    bot2.info, bot2.clock = fi, clock
    bot2.ex.info = fi
    bot2.tick()
    spot, szi = legs(bot2, "HYPE")
    assert spot > 9 and szi < -9
    assert abs(spot + szi) * 40 < MIN_ORDER_USD * 1.5
    assert bot2.state.positions["HYPE"]["status"] == "open"


def test_orphan_positions_block_start(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    bot.load_markets()
    ex.on_tick(bot.markets, clock())
    ex.perp_order(bot.markets["BTC"], False, 0.002, 89000)   # short desnudo que el bot no abrió
    with pytest.raises(OrphanError):
        bot.tick()


def test_hedged_orphan_is_adopted(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path, funding=0.000005)
    bot.load_markets()
    ex.on_tick(bot.markets, clock())
    ex.transfer_usdc(500, to_perp=False)
    ex.spot_order(bot.markets["HYPE"], True, 10, 41)
    ex.perp_order(bot.markets["HYPE"], False, 9.99, 39)
    bot.tick()
    assert bot.state.positions["HYPE"].get("adopted")


def test_rotation_to_much_better_market(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    bot.tick()
    assert list(bot.state.positions) == ["HYPE"]
    # pasadas 30 h, BTC empieza a pagar muchísimo más
    for _ in range(30):
        clock.advance_hours(1)
        bot.tick()
    fi.history["BTC"] = [0.0002] * 168
    fi.set_funding("BTC", 0.0002)
    bot._fh_cache.clear()
    clock.advance_hours(1)
    bot.tick()
    assert list(bot.state.positions) == ["BTC"]
    s, z = legs(bot, "HYPE")
    assert s * 40 < MIN_ORDER_USD and z == 0
    assert abs(delta_usd(bot, "BTC")) < 0.03 * 1000


def test_pause_file_blocks_new_entries(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    (tmp_path / "PAUSE").write_text("")
    bot.tick()
    assert bot.state.positions == {}


def test_api_errors_in_loop_do_not_crash(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path, max_consecutive_errors=2)

    def boom():
        raise ConnectionError("red caída")

    fi.meta_and_ctxs = boom
    bot.run(once=True)
    bot.run(once=True)
    assert bot.consecutive_errors == 2
    assert any("errores seguidos" in msg for _, msg in bot.notify.sent)


def test_thin_spot_book_skips_entry_cleanly(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    fi.empty_books.add("@107")
    bot.tick()
    assert bot.state.positions == {}
    assert ex.account().perp_value == pytest.approx(1000)


def test_two_positions(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path, max_positions=2, capital=2000)
    fi.set_funding("BTC", 0.00005)
    fi.history["BTC"] = [0.00005] * 168
    bot.tick()
    clock.t += 60
    bot.tick()
    assert set(bot.state.positions) == {"HYPE", "BTC"}
    for c in ("HYPE", "BTC"):
        assert abs(delta_usd(bot, c)) < 0.03 * 1000
    a = ex.account()
    for c, p in a.positions.items():
        assert (p.liq_px - bot.markets[c].mark_px) / bot.markets[c].mark_px > 0.3


def test_single_bad_drawdown_reading_is_ignored(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path, max_drawdown_pct=0.02)
    bot.tick()
    fi.spots["HYPE"].mid = 40 * 0.90          # lectura mala puntual
    clock.t += 60
    bot.tick()
    fi.spots["HYPE"].mid = 40.0               # vuelve a la normalidad
    clock.t += 60
    assert bot.tick() == "ok"
    assert "HYPE" in bot.state.positions and not bot.state.halted


def test_missing_market_data_does_not_trigger_drawdown(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path, max_drawdown_pct=0.02)
    bot.tick()
    hype_spot = fi.spots.pop("HYPE")           # el par spot desaparece de la API un momento
    for _ in range(3):
        clock.t += 60
        bot.run(once=True)
    assert not bot.state.halted and "HYPE" in bot.state.positions
    fi.spots["HYPE"] = hype_spot
    clock.t += 60
    assert bot.tick() == "ok"
    assert abs(delta_usd(bot, "HYPE")) < MIN_ORDER_USD * 1.5


def test_error_in_one_coin_still_manages_the_other(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path, max_positions=2, capital=2000)
    fi.set_funding("BTC", 0.00005)
    fi.history["BTC"] = [0.00005] * 168
    bot.tick()
    clock.t += 60
    bot.tick()
    assert set(bot.state.positions) == {"HYPE", "BTC"}
    real = bot.funding_stats

    def broken(m, now):
        if m.coin == "BTC":
            raise ConnectionError("fallo puntual")
        return real(m, now)

    bot.funding_stats = broken
    for _ in range(3):
        clock.advance_hours(1)
        fi.set_funding("HYPE", -0.00002, hours_of_history=1)
        bot._fh_cache.clear()
        bot.run(once=True)
    assert "HYPE" not in bot.state.positions      # HYPE se cerró aunque BTC fallaba
    assert "BTC" in bot.state.positions
    assert bot.consecutive_errors == 3


def test_real_depeg_closes_after_confirmation(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    bot.tick()
    fi.spots["HYPE"].mid = 40 * 0.96          # el spot se queda un 4% por debajo del perp
    clock.t += 60
    bot.tick()
    assert "HYPE" in bot.state.positions      # primera lectura: solo aviso
    clock.t += 60
    bot.tick()
    assert "HYPE" not in bot.state.positions  # se confirma: fuera
    assert not bot.state.halted


def test_stop_keeps_retrying_until_everything_is_closed(tmp_path):
    bot, fi, clock, ex = make_bot(tmp_path)
    bot.tick()
    fi.empty_books.add("@107")                 # el spot no se puede vender de momento
    (tmp_path / "STOP").write_text("")
    clock.t += 60
    assert bot.tick() == "closing"
    assert bot.state.halted and "HYPE" in bot.state.positions
    spot, szi = legs(bot, "HYPE")
    assert abs(spot + szi) * 40 < MIN_ORDER_USD * 1.5   # sigue cubierta mientras tanto
    clock.t += 60
    assert bot.tick() == "closing"
    fi.empty_books.discard("@107")             # vuelve la liquidez
    clock.t += 60
    with pytest.raises(HaltedError):
        bot.tick()
    assert bot.state.positions == {}
    spot, szi = legs(bot, "HYPE")
    assert spot * 40 < MIN_ORDER_USD and szi == 0

"""Bucle principal: arbitraje de funding delta neutral (long spot + short perp) en Hyperliquid.

Reglas de seguridad que el código respeta siempre:
1. La pata difícil (spot) se ejecuta primero y la fácil (perp) la iguala después.
   Si la cobertura falla, se deshace el spot sobrante: nunca se deja exposición abierta a propósito.
2. La verdad son los saldos del exchange, no lo que el bot cree haber hecho: se reconsultan tras cada pata.
3. Antes de la primera orden se guarda en disco que hay una operación en curso; si el proceso muere,
   al reiniciar se reconcilia (se cubre lo que quedó sin cubrir o se termina el cierre).
4. Archivo STOP, drawdown máximo o estado inconsistente -> el bot cierra o se niega a operar.
"""
from __future__ import annotations

import logging
import math
import time
from pathlib import Path
from typing import Callable

from .config import Config
from .executors import AccountState, ExchangeError, Executor
from .hl_api import ApiError, InfoClient
from .markets import (
    HOURS_PER_YEAR, MIN_ORDER_USD, Market, book_mid, build_markets, round_price,
    round_size_down, round_size_up,
)
from .notify import Notifier
from .state import BotState, EquityLog, StateStore
from .strategy import (
    EntryEval, FundingStats, capital_split, compute_funding_stats, evaluate_entry,
    notional_for_budget, should_exit,
)

log = logging.getLogger("delta_bot")


class HaltedError(RuntimeError):
    pass


class OrphanError(RuntimeError):
    pass


def _cents_down(x: float) -> float:
    return math.floor(x * 100) / 100


class Bot:
    def __init__(self, cfg: Config, info: InfoClient, executor: Executor, store: StateStore,
                 notifier: Notifier | None = None, state: BotState | None = None,
                 clock: Callable[[], float] = time.time, workdir: str | Path = "."):
        self.cfg = cfg
        self.info = info
        self.ex = executor
        self.store = store
        self.notify = notifier or Notifier()
        self.state = state if state is not None else store.load()
        self.clock = clock
        self.workdir = Path(workdir)
        self.equity_log = EquityLog(self.workdir / cfg.equity_csv)
        self.markets: dict[str, Market] = {}
        self.consecutive_errors = 0
        self._fh_cache: dict[str, tuple[float, list]] = {}
        self._checked_orphans = False
        self._last_equity_log = 0.0
        self._dd_strikes = 0
        # lo que lee el panel web
        self.last_evals: list[EntryEval] = []
        self.last_tick_at: float | None = None
        self.last_status: str | None = None
        self.last_error: str | None = None
        self._last_block_msg: str | None = None

    # ------------------------------------------------------------------ datos
    def load_markets(self) -> dict[str, Market]:
        self.markets = build_markets(self.info.meta_and_ctxs(), self.info.spot_meta_and_ctxs(),
                                     self.cfg.coins, self.cfg.quote_token)
        return self.markets

    def funding_stats(self, m: Market, now: float) -> FundingStats:
        cached = self._fh_cache.get(m.coin)
        if cached is None or now - cached[0] > self.cfg.funding_cache_seconds:
            hist = self.info.funding_history(m.coin, int((now - 7 * 86400) * 1000))
            self._fh_cache[m.coin] = (now, hist)
        return compute_funding_stats(self._fh_cache[m.coin][1], m.funding_hourly)

    def equity(self, acct: AccountState, markets: dict[str, Market] | None = None) -> float:
        markets = markets if markets is not None else self.markets
        eq = acct.usdc_spot + acct.perp_value
        for m in markets.values():
            eq += acct.spot.get(m.spot_token, 0.0) * m.spot_mid
        return eq

    def slot_budget(self, equity: float) -> float:
        capital = min(self.cfg.capital_usd, equity)
        return capital / self.cfg.max_positions * (1 - self.cfg.cash_buffer_pct)

    def planned_notional(self, equity: float) -> float:
        return min(notional_for_budget(self.cfg, self.slot_budget(equity)), self.cfg.max_position_usd)

    def _save(self) -> None:
        if self.ex.is_paper:
            self.state.paper = self.ex.to_dict()
        self.store.save(self.state)

    # ------------------------------------------------------------------ arranque
    def check_orphans(self, acct: AccountState, markets: dict[str, Market], now: float) -> None:
        """Se niega a operar si la cuenta tiene posiciones que no sabe gestionar."""
        problems = []
        for coin in acct.positions:
            if coin not in markets and coin not in self.state.positions:
                problems.append(f"- posición de perps en {coin}, una moneda que el bot no gestiona")
        for coin, m in markets.items():
            if coin in self.state.positions:
                continue
            spot = acct.spot.get(m.spot_token, 0.0)
            szi = acct.szi(coin)
            spot_usd, perp_usd = spot * m.spot_mid, abs(szi) * m.mark_px
            if spot_usd < MIN_ORDER_USD and perp_usd < MIN_ORDER_USD:
                continue
            delta_usd = (spot + szi) * m.mark_px
            tol = max(2 * MIN_ORDER_USD, self.cfg.delta_tolerance_pct * max(spot_usd, perp_usd))
            if szi < 0 and spot_usd >= MIN_ORDER_USD and abs(delta_usd) <= tol:
                self.state.positions[coin] = {"status": "open", "opened_at": now, "est_apr": 0.0,
                                              "notional": spot_usd, "adopted": True}
                self.notify.warn(f"{coin}: posición cubierta encontrada en la cuenta; el bot la adopta")
            else:
                problems.append(f"- {coin}: spot {spot_usd:,.0f} USD y perp {szi:+} sin cubrir entre sí")
        if problems:
            raise OrphanError(
                "La cuenta tiene posiciones que el bot no abrió y que no están cubiertas:\n"
                + "\n".join(problems)
                + "\nUsa una cuenta dedicada al bot o ciérralas a mano antes de arrancar."
            )

    # ------------------------------------------------------------------ ciclo
    def tick(self) -> str:
        now = self.clock()
        if self.state.halted:
            if not self.state.positions:
                raise HaltedError(self.state.halt_reason or "bot detenido")
            # detenido pero con cierres a medias: se siguen intentando hasta que no quede nada
            self.ex.on_tick(self.load_markets(), now)
            self.close_all(self.state.halt_reason or "bot detenido", now)
            self._save()
            if self.state.positions:
                return "closing"
            raise HaltedError(self.state.halt_reason or "bot detenido")
        markets = self.load_markets()
        self.ex.on_tick(markets, now)
        acct = self.ex.account()
        if not self._checked_orphans:
            self.check_orphans(acct, markets, now)
            self._checked_orphans = True

        eq = self.equity(acct, markets)
        if self.state.initial_equity is None:
            self.state.initial_equity = eq
            self.state.started_at = now
        self.state.peak_equity = max(self.state.peak_equity, eq)
        self._log_equity(now, eq)
        self._save()

        if (self.workdir / "STOP").exists():
            self.notify.warn("Archivo STOP encontrado: cerrando todas las posiciones")
            self.close_all("archivo STOP", now)
            self._halt("parado con el archivo STOP")
            return "stopped" if not self.state.positions else "closing"
        peak = self.state.peak_equity
        # Si falta el precio de una moneda con posición, el capital calculado no es fiable:
        # no se evalúa el drawdown ese ciclo (evita cerrar todo por un fallo de datos).
        priced = all(c in markets for c in self.state.positions)
        if priced and peak > 0 and eq < peak * (1 - self.cfg.max_drawdown_pct):
            self._dd_strikes += 1
            if self._dd_strikes < 2:
                self.notify.warn(f"Drawdown {1 - eq / peak:.2%}: se confirma en el próximo ciclo")
            else:
                self.notify.critical(
                    f"Drawdown {1 - eq / peak:.2%} supera el máximo {self.cfg.max_drawdown_pct:.0%}: cerrando todo"
                )
                self.close_all("drawdown máximo", now)
                self._halt(f"drawdown máximo alcanzado (capital {eq:,.2f}, máximo {peak:,.2f})")
                return "halted" if not self.state.positions else "closing"
        else:
            self._dd_strikes = 0

        held = set(self.state.positions)
        evals = self.evaluate_candidates(markets, eq, now, exclude=held)
        self.last_evals = evals
        best_alt = max((e.est_apr for e in evals if e.ok), default=None)
        slots_full = len(held) >= self.cfg.max_positions

        failures = []
        for coin in list(self.state.positions):
            try:   # un fallo en una moneda no impide gestionar el riesgo de las demás
                self.manage_position(coin, now, best_alt if slots_full else None)
            except Exception as e:  # noqa: BLE001
                log.exception("Error gestionando %s", coin)
                failures.append(f"{coin}: {e}")

        paused = self.paused or failures or self._dd_strikes or \
            self.consecutive_errors >= self.cfg.max_consecutive_errors
        if not paused and len(self.state.positions) < self.cfg.max_positions:
            for ev in evals:
                if ev.ok and ev.coin not in self.state.positions:
                    self.open_position(markets[ev.coin], ev, now)
                    break
        self._save()
        if failures:
            raise RuntimeError("errores gestionando posiciones: " + "; ".join(failures))
        return "ok"

    def step(self) -> str:
        """Un ciclo con su manejo de errores. Nunca lanza excepciones."""
        try:
            status = self.tick()
            self.consecutive_errors = 0
            self.last_error = None
            self._last_block_msg = None
        except (HaltedError, OrphanError) as e:
            status = "halted" if isinstance(e, HaltedError) else "blocked"
            msg = str(e)
            self.last_error = msg
            if msg != self._last_block_msg:   # se avisa una vez, no en cada ciclo
                self.notify.critical(f"El bot no opera: {msg}")
                self._last_block_msg = msg
        except Exception as e:  # noqa: BLE001 - el bucle nunca debe morir por un error puntual
            status = "error"
            self.consecutive_errors += 1
            self.last_error = str(e)
            log.exception("Error en el ciclo")
            n = self.consecutive_errors
            if n == self.cfg.max_consecutive_errors:
                self.notify.critical(f"{n} errores seguidos; sin entradas nuevas hasta que se recupere: {e}")
            elif n == 1:
                self.notify.warn(f"Error en el ciclo (se reintenta): {e}")
        finally:
            try:
                self._save()
            except Exception:  # noqa: BLE001
                log.exception("No se pudo guardar el estado")
        self.last_status = status
        self.last_tick_at = self.clock()
        return status

    def run(self, once: bool = False, sleep: Callable[[float], None] = time.sleep) -> None:
        self.notify.event(
            f"Bot iniciado en modo {self.cfg.mode.upper()} · capital {self.cfg.capital_usd:,.0f} USD · "
            f"monedas {', '.join(self.cfg.coins)}"
        )
        while True:
            status = self.step()
            if once or status in ("stopped", "halted", "blocked"):
                break
            sleep(self.cfg.loop_seconds)

    # ------------------------------------------------------------------ control
    @property
    def paused(self) -> bool:
        return (self.workdir / "PAUSE").exists()

    def set_paused(self, paused: bool) -> None:
        f = self.workdir / "PAUSE"
        if paused and not f.exists():
            f.write_text("")
            self.notify.event("Entradas en pausa: el bot gestiona lo abierto pero no abre nada nuevo")
        elif not paused and f.exists():
            f.unlink()
            self.notify.event("Entradas reanudadas")

    def reset_halt(self) -> None:
        self.state.halted = False
        self.state.halt_reason = None
        self.state.peak_equity = 0.0          # el máximo se recalcula; si no, volvería a saltar
        stop = self.workdir / "STOP"
        if stop.exists():
            stop.unlink()
        self._checked_orphans = False
        self._dd_strikes = 0
        self._last_block_msg = None
        self._save()
        self.notify.event("Bot reactivado")

    def snapshot(self) -> dict:
        """Foto del estado para el panel web. Solo lee; se genera en el hilo del bot."""
        now = self.clock()
        cfg, st = self.cfg, self.state

        def num(x):
            return x if isinstance(x, (int, float)) and math.isfinite(x) else None

        snap: dict = {
            "mode": cfg.mode,
            "now": now,
            "halted": st.halted,
            "halt_reason": st.halt_reason,
            "paused": self.paused,
            "last_tick_at": self.last_tick_at,
            "last_status": self.last_status,
            "last_error": self.last_error,
            "consecutive_errors": self.consecutive_errors,
            "loop_seconds": cfg.loop_seconds,
            "started_at": st.started_at,
            "initial_equity": st.initial_equity,
            "peak_equity": st.peak_equity,
            "equity": None,
            "limits": {
                "capital_usd": cfg.capital_usd, "max_positions": cfg.max_positions,
                "perp_leverage": cfg.perp_leverage, "max_drawdown_pct": cfg.max_drawdown_pct,
                "min_liq_distance": cfg.min_liq_distance, "delta_tolerance_pct": cfg.delta_tolerance_pct,
                "entry_min_apr": cfg.entry_min_apr,
            },
            "balances": None,
            "positions": [],
            "opportunities": [
                {"coin": e.coin, "ok": e.ok, "reasons": e.reasons, "est_apr": num(e.est_apr),
                 "capital_apr": num(e.capital_apr), "breakeven_hours": num(e.breakeven_hours),
                 "basis": num(e.basis)}
                for e in self.last_evals
            ],
        }
        if self.ex.is_paper:
            snap["paper"] = {"funding": self.ex.total_funding, "fees": self.ex.total_fees,
                             "liquidations": self.ex.liquidations}
        if not self.markets:
            return snap
        try:
            acct = self.ex.account()
        except Exception as e:  # noqa: BLE001
            snap["account_error"] = str(e)
            return snap

        snap["equity"] = self.equity(acct)
        snap["balances"] = {"usdc_spot": acct.usdc_spot, "perp_value": acct.perp_value,
                            "perp_free": acct.perp_withdrawable}
        for coin, info in st.positions.items():
            m = self.markets.get(coin)
            if m is None:
                snap["positions"].append({"coin": coin, "status": info.get("status"), "no_data": True})
                continue
            spot = acct.spot.get(m.spot_token, 0.0)
            pos = acct.positions.get(coin)
            szi = pos.szi if pos else 0.0
            liq_dist = (pos.liq_px - m.mark_px) / m.mark_px if pos and pos.liq_px and szi < 0 else None
            snap["positions"].append({
                "coin": coin, "status": info.get("status"), "opened_at": info.get("opened_at"),
                "spot_token": m.spot_token, "spot_qty": spot, "perp_szi": szi,
                "spot_usd": spot * m.spot_mid, "perp_usd": abs(szi) * m.mark_px,
                "delta_usd": (spot + szi) * m.mark_px, "mark_px": m.mark_px,
                "funding_apr_now": m.funding_apr, "est_apr": info.get("est_apr"),
                "liq_px": pos.liq_px if pos else None, "liq_distance": num(liq_dist),
                "basis": m.basis,
            })
        return snap

    def _halt(self, reason: str) -> None:
        self.state.halted = True
        self.state.halt_reason = reason
        self._save()
        self.notify.critical(f"Bot detenido: {reason}. Para reanudar: python -m delta_bot reset-halt")

    def _log_equity(self, now: float, eq: float) -> None:
        if now - self._last_equity_log < 300:
            return
        self._last_equity_log = now
        pos = ";".join(f"{c}:{p.get('notional', 0):.0f}" for c, p in self.state.positions.items())
        aprs = [p.get("est_apr", 0.0) for p in self.state.positions.values()]
        self.equity_log.append(now, eq, self.state.peak_equity, pos, sum(aprs) / len(aprs) if aprs else 0.0)

    # ------------------------------------------------------------------ selección
    def evaluate_candidates(self, markets: dict[str, Market], equity: float, now: float,
                            exclude: set[str] | None = None, full: bool = False) -> list[EntryEval]:
        notional = self.planned_notional(equity)
        out: list[EntryEval] = []
        for coin, m in markets.items():
            if exclude and coin in exclude:
                continue
            try:
                stats = self.funding_stats(m, now)
                if not full and stats.conservative_hourly * HOURS_PER_YEAR < self.cfg.entry_min_apr:
                    out.append(EntryEval(coin, False, ["funding insuficiente"],
                                         est_hourly=stats.conservative_hourly,
                                         est_apr=stats.conservative_hourly * HOURS_PER_YEAR))
                    continue
                spot_book = self.info.l2_book(m.spot_pair)
                perp_book = self.info.l2_book(m.coin)
                out.append(evaluate_entry(m, stats, spot_book, perp_book, notional, self.cfg, now))
            except ApiError as e:
                out.append(EntryEval(coin, False, [f"error de datos: {e}"]))
        out.sort(key=lambda e: e.est_apr, reverse=True)
        return out

    # ------------------------------------------------------------------ ejecución básica
    def spot_trade(self, m: Market, is_buy: bool, sz: float, slips: list[float]) -> float:
        """Orden IOC en spot con deslizamientos crecientes. Devuelve cantidad bruta ejecutada."""
        remaining, total = round_size_down(sz, m.spot_sz_decimals), 0.0
        for slip in slips:
            if remaining <= 0:
                break
            try:
                book = self.info.l2_book(m.spot_pair)
                mid = book_mid(book) or m.spot_mid
                if remaining * mid < MIN_ORDER_USD:
                    break
                px = round_price(mid * (1 + slip) if is_buy else mid * (1 - slip),
                                 m.spot_sz_decimals, True, is_buy)
                f = self.ex.spot_order(m, is_buy, remaining, px)
            except ExchangeError as e:
                self.notify.warn(f"{m.coin}: orden spot rechazada: {e}")
                break
            except ApiError as e:
                log.warning("%s: sin libro spot (%s)", m.coin, e)
                continue
            total += f.filled
            remaining = round_size_down(remaining - f.filled, m.spot_sz_decimals)
        return total

    def hedge_perp(self, m: Market, sz: float, is_buy: bool, reduce_only: bool) -> float:
        """Orden IOC en perps con deslizamientos crecientes. Devuelve cantidad ejecutada."""
        remaining, total = round_size_down(sz, m.perp_sz_decimals), 0.0
        for slip in self.cfg.hedge_slippage_steps:
            if remaining <= 0:
                break
            try:
                book = self.info.l2_book(m.coin)
                mid = book_mid(book) or m.mark_px
                if remaining * mid < MIN_ORDER_USD and not reduce_only:
                    break
                px = round_price(mid * (1 + slip) if is_buy else mid * (1 - slip),
                                 m.perp_sz_decimals, False, is_buy)
                f = self.ex.perp_order(m, is_buy, remaining, px, reduce_only=reduce_only)
            except ExchangeError as e:
                self.notify.warn(f"{m.coin}: orden perp rechazada: {e}")
                break
            except ApiError as e:
                log.warning("%s: sin libro perp (%s)", m.coin, e)
                continue
            total += f.filled
            remaining = round_size_down(remaining - f.filled, m.perp_sz_decimals)
        return total

    def transfer(self, amount: float, to_perp: bool) -> None:
        amount = _cents_down(amount)
        if amount < 1:
            return
        self.ex.transfer_usdc(amount, to_perp)

    def ensure_funding(self, spot_need: float, perp_need: float) -> None:
        """Reparte el USDC entre la cuenta spot y la de perps antes de entrar."""
        acct = self.ex.account()
        spot_avail, perp_free = acct.usdc_spot_available(), acct.perp_withdrawable
        if spot_avail < spot_need:
            amt = min(math.ceil((spot_need - spot_avail) * 100) / 100, max(0.0, perp_free - perp_need))
            self.transfer(amt, to_perp=False)
        elif perp_free < perp_need:
            amt = min(math.ceil((perp_need - perp_free) * 100) / 100, max(0.0, spot_avail - spot_need))
            self.transfer(amt, to_perp=True)

    def _delta(self, m: Market, acct: AccountState | None = None) -> tuple[float, float, float]:
        acct = acct or self.ex.account()
        spot = acct.spot.get(m.spot_token, 0.0)
        szi = acct.szi(m.coin)
        return spot, szi, spot + szi

    # ------------------------------------------------------------------ abrir
    def open_position(self, m: Market, ev: EntryEval, now: float) -> bool:
        coin, cfg = m.coin, self.cfg
        acct = self.ex.account()
        free = acct.usdc_spot_available() + acct.perp_withdrawable
        budget = min(self.slot_budget(self.equity(acct)), free * (1 - cfg.cash_buffer_pct))
        notional = min(notional_for_budget(cfg, budget), ev.notional or math.inf, cfg.max_position_usd)
        if notional < cfg.min_position_usd:
            log.info("%s: capital libre insuficiente para abrir (%.2f USD)", coin, notional)
            return False

        self.state.positions[coin] = {"status": "opening", "opened_at": now,
                                      "est_apr": ev.est_apr, "notional": notional}
        self._save()   # si el proceso muere a partir de aquí, el reinicio lo reconcilia
        self.notify.event(
            f"Abriendo {coin}: {notional:,.0f} USD por pata · funding estimado {ev.est_apr:.1%} anual "
            f"({ev.capital_apr:.1%} sobre capital) · comisiones cubiertas en {ev.breakeven_hours:.0f} h"
        )
        try:
            self.ex.set_leverage(coin, cfg.perp_leverage)
            spot_need, perp_need = capital_split(cfg, notional)
            self.ensure_funding(spot_need, perp_need)

            target = notional / m.spot_mid
            n = max(1, math.ceil(notional / cfg.chunk_usd))
            per = target / n
            hedge_failed = False
            for _ in range(n):
                acct = self.ex.account()
                have = acct.spot.get(m.spot_token, 0.0)
                chunk = min(per, target - have)
                if chunk * m.spot_mid < MIN_ORDER_USD:
                    break
                gross = round_size_up(chunk / (1 - cfg.spot_taker_fee), m.spot_sz_decimals)
                # colchón del 0,5% por si el mid del libro difiere del mid de contexto
                affordable = acct.usdc_spot_available() / (m.spot_mid * (1 + cfg.max_slippage_pct) * 1.005)
                gross = min(gross, round_size_down(affordable, m.spot_sz_decimals))
                if gross * m.spot_mid < MIN_ORDER_USD:
                    break
                bought = self.spot_trade(m, True, gross, [cfg.max_slippage_pct])
                if bought <= 0:
                    self.notify.warn(f"{coin}: el spot no se ejecutó (liquidez); se para la entrada")
                    break
                if not self._hedge_new_spot(m):
                    hedge_failed = True
                    break
            if hedge_failed:
                self._unwind_unhedged_spot(m)
            self.fix_delta(m)
        finally:
            self._finish_opening(m)
        return coin in self.state.positions

    def _hedge_new_spot(self, m: Market) -> bool:
        spot, szi, delta = self._delta(m)
        hz = round_size_down(delta, m.perp_sz_decimals)
        if hz * m.mark_px < MIN_ORDER_USD:
            return True   # residuo pequeño: se cubre en el siguiente trozo o en fix_delta
        filled = self.hedge_perp(m, hz, is_buy=False, reduce_only=False)
        missing = (hz - filled) * m.mark_px
        if missing > max(MIN_ORDER_USD, self.cfg.delta_tolerance_pct * spot * m.spot_mid):
            self.notify.critical(f"{m.coin}: no se pudo cubrir {missing:,.0f} USD de spot en perps")
            return False
        return True

    def _unwind_unhedged_spot(self, m: Market) -> None:
        spot, szi, delta = self._delta(m)
        excess = round_size_down(delta, m.spot_sz_decimals)
        if excess * m.spot_mid >= MIN_ORDER_USD:
            sold = self.spot_trade(m, False, excess, self.cfg.hedge_slippage_steps)
            self.notify.warn(f"{m.coin}: vendido el spot sin cubrir ({sold} de {excess} {m.spot_token})")

    def _finish_opening(self, m: Market) -> None:
        info = self.state.positions.get(m.coin)
        if info is None or info.get("status") != "opening":
            return
        spot, szi, delta = self._delta(m)
        if spot * m.spot_mid < MIN_ORDER_USD and abs(szi) * m.mark_px < MIN_ORDER_USD:
            self.state.positions.pop(m.coin, None)
            self.notify.warn(f"{m.coin}: no se abrió ninguna posición")
        else:
            info["status"] = "open"
            info["notional"] = spot * m.spot_mid
            self.notify.event(
                f"{m.coin} abierta: {spot:.6g} {m.spot_token} en spot, short {szi:.6g} en perps "
                f"(delta {delta * m.mark_px:+.2f} USD)"
            )
        self._save()

    # ------------------------------------------------------------------ gestionar
    def manage_position(self, coin: str, now: float, best_alt_apr: float | None) -> None:
        info = self.state.positions[coin]
        m = self.markets.get(coin)
        if m is None:
            self.notify.critical(f"{coin}: no hay datos de mercado; la posición no se puede gestionar")
            return
        spot, szi, _ = self._delta(m)
        if (spot * m.spot_mid < MIN_ORDER_USD and abs(szi) * m.mark_px < MIN_ORDER_USD
                and info.get("status") != "opening"):
            self.notify.event(f"{coin}: ya no hay posición en la cuenta; se da por cerrada")
            self.state.positions.pop(coin, None)
            return
        if info.get("status") == "closing":
            self.close_position(m, "terminar un cierre a medias", now)
            return
        if info.get("status") == "opening":
            self.notify.warn(f"{coin}: posición a medio abrir tras un reinicio; reconciliando")
            self.fix_delta(m)
            self._finish_opening(m)
            if coin not in self.state.positions:
                return

        self.fix_delta(m)
        self.protect_margin(m, now)
        if coin not in self.state.positions:
            return
        # una sola lectura de precio separada puede ser un fallo de datos: se confirma un ciclo después
        if abs(m.basis) >= self.cfg.depeg_exit_pct:
            if not info.get("depeg_strike"):
                info["depeg_strike"] = True
                self.notify.warn(f"{coin}: spot y perp separados {m.basis:+.2%}; se confirma en el próximo ciclo")
                return
        else:
            info.pop("depeg_strike", None)
        stats = self.funding_stats(m, now)
        reason = should_exit(info["opened_at"], stats, m, self.cfg, now, best_alt_apr)
        if reason:
            self.close_position(m, reason, now)

    def fix_delta(self, m: Market) -> bool:
        """Iguala las dos patas si se han separado más de la tolerancia."""
        spot, szi, delta = self._delta(m)
        notional = max(spot, abs(szi)) * m.mark_px
        tol = max(1.5 * MIN_ORDER_USD, self.cfg.delta_tolerance_pct * notional)
        if abs(delta) * m.mark_px <= tol:
            return True
        sz = round_size_down(abs(delta), m.perp_sz_decimals)
        if sz * m.mark_px < MIN_ORDER_USD:
            return True
        if delta > 0:
            filled = self.hedge_perp(m, sz, is_buy=False, reduce_only=szi > 0)
            if filled < sz * 0.99:
                # sin margen para más short: se vende el spot sobrante
                rest = round_size_down(sz - filled, m.spot_sz_decimals)
                if rest * m.spot_mid >= MIN_ORDER_USD:
                    self.spot_trade(m, False, rest, self.cfg.hedge_slippage_steps)
        else:
            filled = self.hedge_perp(m, sz, is_buy=True, reduce_only=szi < 0)
        _, _, after = self._delta(m)
        ok = abs(after) * m.mark_px <= tol
        msg = f"{m.coin}: delta corregido de {delta * m.mark_px:+.2f} a {after * m.mark_px:+.2f} USD"
        (self.notify.info if ok else self.notify.critical)(msg if ok else msg + " (fuera de tolerancia)")
        return ok

    def protect_margin(self, m: Market, now: float) -> None:
        """Aleja el precio de liquidación del short: primero con USDC libre, si no reduciendo."""
        acct = self.ex.account()
        pos = acct.positions.get(m.coin)
        if pos is None or pos.szi >= 0 or pos.liq_px is None:
            return
        dist = (pos.liq_px - m.mark_px) / m.mark_px
        if dist >= self.cfg.min_liq_distance:
            return
        self.notify.warn(f"{m.coin}: liquidación a {dist:.1%} del precio; protegiendo el margen")
        idle = acct.usdc_spot_available()
        if idle >= 5:
            self.transfer(idle, to_perp=True)
            acct = self.ex.account()
            pos = acct.positions.get(m.coin)
            if pos is None or pos.liq_px is None or \
                    (pos.liq_px - m.mark_px) / m.mark_px >= self.cfg.min_liq_distance:
                return
        frac = self.cfg.delever_fraction * (2 if dist < self.cfg.min_liq_distance / 2 else 1)
        dec = min(m.spot_sz_decimals, m.perp_sz_decimals)
        cut = round_size_down(-pos.szi * min(frac, 1.0), dec)
        if cut * m.mark_px < MIN_ORDER_USD:
            self.close_position(m, "margen insuficiente y posición demasiado pequeña para reducir", now)
            return
        sold = self.spot_trade(m, False, cut, self.cfg.hedge_slippage_steps)
        if sold <= 0:
            self.notify.critical(f"{m.coin}: no se pudo vender spot para reducir; se reintenta en el próximo ciclo")
            return
        self.hedge_perp(m, round_size_down(sold, m.perp_sz_decimals), is_buy=True, reduce_only=True)
        acct = self.ex.account()
        self.transfer(acct.usdc_spot_available(), to_perp=True)
        info = self.state.positions.get(m.coin)
        if info is not None:
            info["notional"] = acct.spot.get(m.spot_token, 0.0) * m.spot_mid
        acct = self.ex.account()
        pos = acct.positions.get(m.coin)
        new_dist = (pos.liq_px - m.mark_px) / m.mark_px if pos and pos.liq_px else math.inf
        self.notify.warn(f"{m.coin}: posición reducida un {frac:.0%}; liquidación ahora a {new_dist:.1%}")

    # ------------------------------------------------------------------ cerrar
    def close_position(self, m: Market, reason: str, now: float) -> bool:
        coin, cfg = m.coin, self.cfg
        info = self.state.positions.setdefault(coin, {"opened_at": now, "est_apr": 0.0, "notional": 0.0})
        if info.get("status") != "closing":
            self.notify.event(f"Cerrando {coin}: {reason}")
        info["status"] = "closing"
        self._save()

        acct = self.ex.account()
        spot_avail = acct.spot_available(m.spot_token)
        notional = max(spot_avail, abs(acct.szi(coin))) * m.mark_px
        n = max(1, math.ceil(notional / cfg.chunk_usd))
        per = spot_avail / n
        for i in range(n):
            acct = self.ex.account()
            avail = acct.spot_available(m.spot_token)
            sell = round_size_down(avail if i == n - 1 else min(per, avail), m.spot_sz_decimals)
            if sell * m.spot_mid >= MIN_ORDER_USD:
                self.spot_trade(m, False, sell, cfg.hedge_slippage_steps)
            spot, szi, delta = self._delta(m)
            if szi < 0 and delta < 0:
                cover = round_size_down(min(-delta, -szi), m.perp_sz_decimals)
                if cover * m.mark_px >= MIN_ORDER_USD:
                    self.hedge_perp(m, cover, is_buy=True, reduce_only=True)

        spot, szi, _ = self._delta(m)
        if spot * m.spot_mid < MIN_ORDER_USD and szi != 0:
            self.hedge_perp(m, abs(szi), is_buy=szi < 0, reduce_only=True)
            spot, szi, _ = self._delta(m)

        done = spot * m.spot_mid < MIN_ORDER_USD and abs(szi) * m.mark_px < MIN_ORDER_USD
        if done:
            self.state.positions.pop(coin, None)
            held_h = (now - info.get("opened_at", now)) / 3600
            self.notify.event(f"{coin} cerrada tras {held_h:.1f} h ({reason})")
        else:
            self.notify.warn(
                f"{coin}: cierre incompleto (spot {spot:.6g}, perp {szi:+.6g}); se reintenta en el próximo ciclo"
            )
        self._save()
        return done

    def close_all(self, reason: str, now: float, include_untracked: bool = False) -> None:
        if not self.markets:
            self.load_markets()
        if include_untracked:
            acct = self.ex.account()
            for coin, m in self.markets.items():
                legs = acct.spot.get(m.spot_token, 0.0) * m.spot_mid + abs(acct.szi(coin)) * m.mark_px
                if legs >= MIN_ORDER_USD and coin not in self.state.positions:
                    self.state.positions[coin] = {"status": "open", "opened_at": now,
                                                  "est_apr": 0.0, "notional": 0.0}
        for coin in list(self.state.positions):
            m = self.markets.get(coin)
            if m is None:
                self.notify.critical(f"{coin}: sin datos de mercado; ciérrala a mano")
                continue
            self.close_position(m, reason, now)

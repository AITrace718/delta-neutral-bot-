"""Ejecución de órdenes: simulada (paper) o real (SDK oficial de Hyperliquid)."""
from __future__ import annotations

import logging
import math
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from .config import Config
from .hl_api import InfoClient
from .markets import Market

log = logging.getLogger(__name__)


class ExchangeError(RuntimeError):
    """El exchange rechazó la orden o la transferencia."""


@dataclass
class Fill:
    filled: float = 0.0
    avg_px: float = 0.0


@dataclass
class PerpPos:
    coin: str
    szi: float               # negativo = short
    entry_px: float
    liq_px: float | None
    margin_used: float
    upnl: float


@dataclass
class AccountState:
    usdc_spot: float                      # USDC en la cuenta spot (total)
    spot: dict[str, float]                # token -> saldo total
    spot_hold: dict[str, float] = field(default_factory=dict)
    perp_value: float = 0.0               # valor de la cuenta de perps (incluye PnL no realizado)
    perp_withdrawable: float = 0.0
    positions: dict[str, PerpPos] = field(default_factory=dict)

    def spot_available(self, token: str) -> float:
        return max(0.0, self.spot.get(token, 0.0) - self.spot_hold.get(token, 0.0))

    def usdc_spot_available(self) -> float:
        return max(0.0, self.usdc_spot - self.spot_hold.get("USDC", 0.0))

    def szi(self, coin: str) -> float:
        p = self.positions.get(coin)
        return p.szi if p else 0.0


class Executor(ABC):
    is_paper = False

    def on_tick(self, markets: dict[str, Market], now: float) -> None:
        """Se llama al principio de cada ciclo."""

    @abstractmethod
    def account(self) -> AccountState: ...

    @abstractmethod
    def spot_order(self, m: Market, is_buy: bool, sz: float, limit_px: float) -> Fill: ...

    @abstractmethod
    def perp_order(self, m: Market, is_buy: bool, sz: float, limit_px: float,
                   reduce_only: bool = False) -> Fill: ...

    @abstractmethod
    def transfer_usdc(self, amount: float, to_perp: bool) -> None: ...

    @abstractmethod
    def set_leverage(self, coin: str, leverage: int) -> None: ...

    def to_dict(self) -> dict | None:
        return None


# ======================================================================
# Paper trading: libros reales, saldos simulados
# ======================================================================
class PaperExecutor(Executor):
    """Simula Hyperliquid en modo estándar (cuenta spot y cuenta perps separadas).

    - Rellena órdenes IOC recorriendo el libro real hasta el precio límite.
    - Comisión spot en el activo recibido; comisión perp en USDC.
    - Funding cada hora en punto sobre el precio oráculo.
    - Liquidación cuando el valor de la cuenta de perps cae por debajo del margen de mantenimiento.
    """

    is_paper = True

    def __init__(self, cfg: Config, info: InfoClient, now: float, data: dict | None = None):
        self.cfg = cfg
        self.info = info
        d = data or {}
        self.usdc_spot: float = d.get("usdc_spot", 0.0)
        self.usdc_perp: float = d.get("usdc_perp", cfg.capital_usd)  # un depósito llega a perps
        self.tokens: dict[str, float] = dict(d.get("tokens", {}))
        self.positions: dict[str, dict] = {k: dict(v) for k, v in d.get("positions", {}).items()}
        self.leverage: dict[str, int] = dict(d.get("leverage", {}))
        self.last_funding_hour: int = d.get("last_funding_hour", int(now // 3600))
        self.total_fees: float = d.get("total_fees", 0.0)
        self.total_funding: float = d.get("total_funding", 0.0)
        self.liquidations: int = d.get("liquidations", 0)
        self.markets: dict[str, Market] = {}

    def to_dict(self) -> dict:
        return {
            "usdc_spot": self.usdc_spot, "usdc_perp": self.usdc_perp, "tokens": self.tokens,
            "positions": self.positions, "leverage": self.leverage,
            "last_funding_hour": self.last_funding_hour, "total_fees": self.total_fees,
            "total_funding": self.total_funding, "liquidations": self.liquidations,
        }

    # ---------------- ciclo ----------------
    def on_tick(self, markets: dict[str, Market], now: float) -> None:
        self.markets = markets
        hour = int(now // 3600)
        hours = min(hour - self.last_funding_hour, 48)
        if hours > 0:
            for coin, pos in self.positions.items():
                m = markets.get(coin)
                if m is None:
                    continue
                pay = -pos["szi"] * m.oracle_px * m.funding_hourly * hours
                self.usdc_perp += pay
                self.total_funding += pay
            if hours > 1:
                log.info("[paper] funding de %d horas aplicado de golpe", hours)
        self.last_funding_hour = hour
        self._check_liquidation()

    def _mark(self, coin: str) -> float:
        m = self.markets.get(coin)
        if m is None:
            raise ExchangeError(f"sin precio para {coin}")
        return m.mark_px

    def _lev(self, coin: str) -> int:
        return self.leverage.get(coin, self.cfg.perp_leverage)

    def _mm_rate(self, coin: str) -> float:
        m = self.markets.get(coin)
        max_lev = m.max_leverage if m else 3
        return 1 / (2 * max_lev)   # mantenimiento = mitad del margen inicial al apalancamiento máximo

    def _upnl(self, coin: str) -> float:
        p = self.positions[coin]
        return p["szi"] * (self._mark(coin) - p["entry_px"])

    def _perp_value(self) -> float:
        return self.usdc_perp + sum(self._upnl(c) for c in self.positions)

    def _margin_used(self) -> float:
        return sum(abs(p["szi"]) * self._mark(c) / self._lev(c) for c, p in self.positions.items())

    def _maintenance(self) -> float:
        return sum(abs(p["szi"]) * self._mark(c) * self._mm_rate(c) for c, p in self.positions.items())

    def _check_liquidation(self) -> None:
        if not self.positions or any(c not in self.markets for c in self.positions):
            return
        value = self._perp_value()
        mm = self._maintenance()
        if value < mm:
            log.critical("[paper] LIQUIDACIÓN: valor %.2f < mantenimiento %.2f", value, mm)
            self.usdc_perp = max(0.0, value - mm)
            self.positions.clear()
            self.liquidations += 1

    def _liq_px(self, coin: str) -> float | None:
        p = self.positions[coin]
        s = abs(p["szi"])
        mr = self._mm_rate(coin)
        others_upnl = sum(self._upnl(c) for c in self.positions if c != coin)
        others_mm = sum(abs(q["szi"]) * self._mark(c) * self._mm_rate(c)
                        for c, q in self.positions.items() if c != coin)
        c_eff = self.usdc_perp + others_upnl - others_mm
        if p["szi"] < 0:
            px = (c_eff + s * p["entry_px"]) / (s * (1 + mr))
        else:
            px = (s * p["entry_px"] - c_eff) / (s * (1 - mr))
        return px if px > 0 else None

    # ---------------- lectura ----------------
    def account(self) -> AccountState:
        positions = {}
        for coin, p in self.positions.items():
            mark = self._mark(coin)
            positions[coin] = PerpPos(
                coin=coin, szi=p["szi"], entry_px=p["entry_px"], liq_px=self._liq_px(coin),
                margin_used=abs(p["szi"]) * mark / self._lev(coin), upnl=self._upnl(coin),
            )
        value = self._perp_value()
        return AccountState(
            usdc_spot=self.usdc_spot, spot={k: v for k, v in self.tokens.items() if v > 0},
            perp_value=value, perp_withdrawable=max(0.0, value - self._margin_used()),
            positions=positions,
        )

    # ---------------- órdenes ----------------
    def _walk(self, book_coin: str, is_buy: bool, sz: float, limit_px: float) -> Fill:
        book = self.info.l2_book(book_coin)
        levels = book.get("levels", [[], []])
        side = levels[1] if is_buy else levels[0]
        remaining, filled, cost = sz, 0.0, 0.0
        for lvl in side:
            px = float(lvl["px"])
            if (is_buy and px > limit_px) or (not is_buy and px < limit_px):
                break
            take = min(remaining, float(lvl["sz"]))
            filled += take
            cost += take * px
            remaining -= take
            if remaining <= 1e-12:
                break
        return Fill(filled, cost / filled) if filled > 0 else Fill()

    def spot_order(self, m: Market, is_buy: bool, sz: float, limit_px: float) -> Fill:
        if sz <= 0:
            return Fill()
        fee = self.cfg.spot_taker_fee
        if is_buy:
            if sz * limit_px > self.usdc_spot + 1e-9:
                raise ExchangeError("Insufficient spot balance (USDC)")
        elif sz > self.tokens.get(m.spot_token, 0.0) + 1e-12:
            raise ExchangeError(f"Insufficient spot balance ({m.spot_token})")
        f = self._walk(m.spot_pair, is_buy, sz, limit_px)
        if f.filled <= 0:
            return f
        if is_buy:
            self.usdc_spot -= f.filled * f.avg_px
            self.tokens[m.spot_token] = self.tokens.get(m.spot_token, 0.0) + f.filled * (1 - fee)
        else:
            self.tokens[m.spot_token] -= f.filled
            self.usdc_spot += f.filled * f.avg_px * (1 - fee)
        self.total_fees += f.filled * f.avg_px * fee
        return f

    def perp_order(self, m: Market, is_buy: bool, sz: float, limit_px: float,
                   reduce_only: bool = False) -> Fill:
        if sz <= 0:
            return Fill()
        coin = m.coin
        cur = self.positions.get(coin, {"szi": 0.0, "entry_px": 0.0})
        szi = cur["szi"]
        if reduce_only:
            if szi == 0 or (szi > 0) == is_buy:
                raise ExchangeError("Reduce only order would increase position")
            sz = min(sz, abs(szi))
        f = self._walk(coin, is_buy, sz, limit_px)
        if f.filled <= 0:
            return f
        signed = f.filled if is_buy else -f.filled
        new = szi + signed
        increasing = szi == 0 or (szi > 0) == (signed > 0)
        if increasing:
            extra_margin = f.filled * self._mark(coin) / self._lev(coin)
            free = self._perp_value() - self._margin_used()
            if extra_margin > free + 1e-9:
                raise ExchangeError("Insufficient margin to place order")
            entry = (abs(szi) * cur["entry_px"] + f.filled * f.avg_px) / abs(new)
        else:
            closed = min(f.filled, abs(szi))
            self.usdc_perp += closed * (f.avg_px - cur["entry_px"]) * (1 if szi > 0 else -1)
            entry = cur["entry_px"] if abs(f.filled) <= abs(szi) else f.avg_px
        fee = f.filled * f.avg_px * self.cfg.perp_taker_fee
        self.usdc_perp -= fee
        self.total_fees += fee
        if abs(new) < 1e-12:
            self.positions.pop(coin, None)
        else:
            self.positions[coin] = {"szi": new, "entry_px": entry}
        return f

    def transfer_usdc(self, amount: float, to_perp: bool) -> None:
        if amount <= 0:
            return
        if to_perp:
            if amount > self.usdc_spot + 1e-9:
                raise ExchangeError("Insufficient spot USDC for transfer")
            self.usdc_spot -= amount
            self.usdc_perp += amount
        else:
            withdrawable = self._perp_value() - self._margin_used() if self.positions else self.usdc_perp
            if amount > withdrawable + 1e-9:
                raise ExchangeError("Insufficient withdrawable perp balance")
            self.usdc_perp -= amount
            self.usdc_spot += amount

    def set_leverage(self, coin: str, leverage: int) -> None:
        self.leverage[coin] = int(leverage)


# ======================================================================
# Real: SDK oficial (pip install hyperliquid-python-sdk)
# ======================================================================
NO_MATCH_HINTS = ("could not immediately match", "no resting orders", "would not immediately match")


def parse_order_response(resp) -> Fill:
    """Convierte la respuesta de `Exchange.order` en un Fill o lanza ExchangeError."""
    if not isinstance(resp, dict) or resp.get("status") != "ok":
        raise ExchangeError(f"orden rechazada: {resp}")
    data = resp.get("response", {}).get("data", {})
    statuses = data.get("statuses") or []
    if not statuses:
        raise ExchangeError(f"respuesta sin estados: {resp}")
    st = statuses[0]
    if isinstance(st, dict) and "filled" in st:
        return Fill(float(st["filled"]["totalSz"]), float(st["filled"]["avgPx"]))
    if isinstance(st, dict) and "error" in st:
        err = str(st["error"])
        if any(h in err.lower() for h in NO_MATCH_HINTS):
            return Fill()
        raise ExchangeError(err)
    if isinstance(st, dict) and "resting" in st:
        # con IOC no debería pasar; se trata como no ejecutada y el llamante reconsulta saldos
        log.warning("orden IOC quedó en el libro: %s", st)
        return Fill()
    raise ExchangeError(f"estado de orden desconocido: {st}")


class LiveExecutor(Executor):
    def __init__(self, cfg: Config, info: InfoClient, secret_key: str, account_address: str,
                 base_url: str):
        try:
            from eth_account import Account
            from hyperliquid.exchange import Exchange
        except ImportError as e:  # pragma: no cover - depende del entorno del usuario
            raise RuntimeError(
                "Falta el SDK de Hyperliquid. Instálalo con: pip install hyperliquid-python-sdk"
            ) from e
        self.cfg = cfg
        self.info = info
        wallet = Account.from_key(secret_key)
        self.address = account_address or wallet.address
        self.ex = Exchange(wallet, base_url, account_address=self.address)
        self.quote = cfg.quote_token
        self.settle_seconds = 0.5

    def account(self) -> AccountState:
        ch = self.info.clearinghouse_state(self.address)
        sp = self.info.spot_clearinghouse_state(self.address)
        positions: dict[str, PerpPos] = {}
        for ap in ch.get("assetPositions", []):
            p = ap.get("position", {})
            szi = float(p.get("szi", 0) or 0)
            if szi == 0:
                continue
            liq = p.get("liquidationPx")
            positions[p["coin"]] = PerpPos(
                coin=p["coin"], szi=szi, entry_px=float(p.get("entryPx") or 0),
                liq_px=float(liq) if liq not in (None, "") else None,
                margin_used=float(p.get("marginUsed") or 0),
                upnl=float(p.get("unrealizedPnl") or 0),
            )
        spot: dict[str, float] = {}
        hold: dict[str, float] = {}
        usdc = 0.0
        for b in sp.get("balances", []):
            coin, total, h = b["coin"], float(b.get("total", 0)), float(b.get("hold", 0))
            if coin == self.quote:
                usdc = total
                hold[coin] = h
            elif total > 0:
                spot[coin] = total
                hold[coin] = h
        value = float(ch.get("marginSummary", {}).get("accountValue", 0) or 0)
        if positions and value <= 0:
            raise ExchangeError(
                "Hay posiciones de perps pero el valor de la cuenta de perps es 0. "
                "¿La cuenta está en 'unified account' o 'portfolio margin'? "
                "El bot necesita el modo estándar (spot y perps separados)."
            )
        return AccountState(
            usdc_spot=usdc, spot=spot, spot_hold=hold, perp_value=value,
            perp_withdrawable=float(ch.get("withdrawable", 0) or 0), positions=positions,
        )

    def _ioc(self, name: str, is_buy: bool, sz: float, px: float, reduce_only: bool) -> Fill:
        resp = self.ex.order(name, is_buy, sz, px, {"limit": {"tif": "Ioc"}}, reduce_only=reduce_only)
        fill = parse_order_response(resp)
        time.sleep(self.settle_seconds)   # deja que la API refleje el fill antes de releer saldos
        log.info("orden %s %s sz=%s px=%s -> filled=%s @ %s", name, "BUY" if is_buy else "SELL",
                 sz, px, fill.filled, fill.avg_px)
        return fill

    def spot_order(self, m: Market, is_buy: bool, sz: float, limit_px: float) -> Fill:
        return self._ioc(m.spot_pair, is_buy, sz, limit_px, reduce_only=False)

    def perp_order(self, m: Market, is_buy: bool, sz: float, limit_px: float,
                   reduce_only: bool = False) -> Fill:
        return self._ioc(m.coin, is_buy, sz, limit_px, reduce_only=reduce_only)

    def transfer_usdc(self, amount: float, to_perp: bool) -> None:
        amount = math.floor(amount * 100) / 100
        if amount <= 0:
            return
        resp = self.ex.usd_class_transfer(amount, to_perp)
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            raise ExchangeError(f"transferencia rechazada: {resp}")
        time.sleep(self.settle_seconds)
        log.info("transferidos %.2f USDC %s", amount, "spot->perps" if to_perp else "perps->spot")

    def set_leverage(self, coin: str, leverage: int) -> None:
        resp = self.ex.update_leverage(int(leverage), coin, is_cross=True)
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            raise ExchangeError(f"no se pudo fijar el apalancamiento de {coin}: {resp}")

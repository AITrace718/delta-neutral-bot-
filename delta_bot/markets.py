"""Datos de mercado: une cada perpetuo con su token spot, redondeos y libro de órdenes."""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_UP, Decimal

log = logging.getLogger(__name__)
_warned: set[str] = set()


def _warn_once(key: str, msg: str, *args) -> None:
    if key not in _warned:
        _warned.add(key)
        log.warning(msg, *args)

PERP_MAX_DECIMALS = 6
SPOT_MAX_DECIMALS = 8
MIN_ORDER_USD = 10.0   # Hyperliquid rechaza órdenes de menos de 10 USD
HOURS_PER_YEAR = 24 * 365


@dataclass
class Market:
    coin: str               # nombre del perpetuo, p. ej. "BTC"
    perp_sz_decimals: int
    max_leverage: int
    mark_px: float
    oracle_px: float
    perp_mid: float
    funding_hourly: float   # tasa de la hora en curso (positiva = los longs pagan a los shorts)
    perp_volume_usd: float
    open_interest: float
    spot_token: str         # p. ej. "UBTC"
    spot_pair: str          # nombre del par para órdenes y libro, p. ej. "@142"
    spot_asset: int         # 10000 + índice del par
    spot_sz_decimals: int
    spot_mid: float
    spot_volume_usd: float

    @property
    def basis(self) -> float:
        """Diferencia relativa entre el perp y el spot."""
        return (self.mark_px - self.spot_mid) / self.spot_mid

    @property
    def funding_apr(self) -> float:
        return self.funding_hourly * HOURS_PER_YEAR


# ----------------------------------------------------------------------
# Redondeos (reglas de tick y lote de Hyperliquid)
# ----------------------------------------------------------------------
def _quant(decimals: int) -> Decimal:
    return Decimal(1).scaleb(-decimals)


def round_size_down(sz: float, decimals: int) -> float:
    if sz <= 0:
        return 0.0
    return float(Decimal(repr(sz)).quantize(_quant(decimals), rounding=ROUND_DOWN))


def round_size_up(sz: float, decimals: int) -> float:
    if sz <= 0:
        return 0.0
    return float(Decimal(repr(sz)).quantize(_quant(decimals), rounding=ROUND_UP))


def round_price(px: float, sz_decimals: int, is_spot: bool, is_buy: bool) -> float:
    """Máximo 5 cifras significativas y MAX_DECIMALS - szDecimals decimales.

    Redondea en contra de la agresividad: una compra nunca queda por encima del
    límite pedido y una venta nunca por debajo.
    """
    if px <= 0 or not math.isfinite(px):
        raise ValueError(f"precio inválido: {px}")
    max_dec = max((SPOT_MAX_DECIMALS if is_spot else PERP_MAX_DECIMALS) - sz_decimals, 0)
    d = Decimal(repr(px))
    sig_dec = 4 - d.adjusted()          # decimales que permiten 5 cifras significativas
    dec = max(min(max_dec, sig_dec), 0)  # los enteros siempre valen
    rounding = ROUND_DOWN if is_buy else ROUND_UP
    out = float(d.quantize(_quant(dec), rounding=rounding))
    if out <= 0:
        raise ValueError(f"precio {px} redondea a 0")
    return out


# ----------------------------------------------------------------------
# Libro de órdenes
# ----------------------------------------------------------------------
def best_bid_ask(book: dict) -> tuple[float | None, float | None]:
    bids, asks = book.get("levels", [[], []])[:2]
    bid = float(bids[0]["px"]) if bids else None
    ask = float(asks[0]["px"]) if asks else None
    return bid, ask


def book_mid(book: dict) -> float | None:
    bid, ask = best_bid_ask(book)
    if bid is None or ask is None:
        return None
    return (bid + ask) / 2


def vwap_for_notional(book: dict, is_buy: bool, notional_usd: float) -> float | None:
    """Precio medio de ejecutar `notional_usd` contra el libro; None si no hay profundidad."""
    levels = book.get("levels", [[], []])
    side = levels[1] if is_buy else levels[0]
    remaining = notional_usd
    qty = 0.0
    cost = 0.0
    for lvl in side:
        px = float(lvl["px"])
        lvl_usd = float(lvl["sz"]) * px
        take = min(remaining, lvl_usd)
        qty += take / px
        cost += take
        remaining -= take
        if remaining <= 1e-9:
            return cost / qty
    return None


def slippage_vs_mid(book: dict, is_buy: bool, notional_usd: float) -> float:
    """Coste de ejecución frente al mid en fracción (0.001 = 0,1%). inf si no hay liquidez."""
    mid = book_mid(book)
    avg = vwap_for_notional(book, is_buy, notional_usd)
    if mid is None or avg is None:
        return math.inf
    return (avg - mid) / mid if is_buy else (mid - avg) / mid


# ----------------------------------------------------------------------
# Construcción de mercados
# ----------------------------------------------------------------------
def _f(x, default: float = 0.0) -> float:
    try:
        return float(x) if x is not None else default
    except (TypeError, ValueError):
        return default


def build_markets(meta_ctxs: list, spot_meta_ctxs: list, coin_map: dict[str, str],
                  quote_token: str = "USDC") -> dict[str, Market]:
    meta, ctxs = meta_ctxs
    perps: dict[str, tuple[dict, dict]] = {}
    for u, c in zip(meta["universe"], ctxs):
        if u.get("isDelisted"):
            continue
        perps[u["name"]] = (u, c)

    smeta, sctxs = spot_meta_ctxs
    tokens = {t["index"]: t for t in smeta["tokens"]}
    sctx_by_coin = {c["coin"]: c for c in sctxs if isinstance(c, dict) and c.get("coin")}

    # token base -> (par, ctx, token base). Si hay varios pares contra el mismo quote, el de más volumen.
    spot_pairs: dict[str, tuple[dict, dict, dict]] = {}
    for i, pair in enumerate(smeta["universe"]):
        base_i, quote_i = pair["tokens"]
        base, quote = tokens.get(base_i), tokens.get(quote_i)
        if base is None or quote is None or quote["name"] != quote_token:
            continue
        ctx = sctx_by_coin.get(pair["name"])
        if ctx is None and i < len(sctxs):
            ctx = sctxs[i]
        if ctx is None:
            continue
        prev = spot_pairs.get(base["name"])
        if prev is None or _f(ctx.get("dayNtlVlm")) > _f(prev[1].get("dayNtlVlm")):
            spot_pairs[base["name"]] = (pair, ctx, base)

    markets: dict[str, Market] = {}
    for coin, token in coin_map.items():
        if coin not in perps:
            _warn_once(f"perp:{coin}", "El perpetuo %s no existe en esta red; se ignora", coin)
            continue
        if token not in spot_pairs:
            _warn_once(f"spot:{token}", "No hay par spot %s/%s; %s se ignora", token, quote_token, coin)
            continue
        u, c = perps[coin]
        pair, sctx, base = spot_pairs[token]
        mark = _f(c.get("markPx"))
        spot_mid = _f(sctx.get("midPx")) or _f(sctx.get("markPx"))
        if mark <= 0 or spot_mid <= 0:
            log.warning("%s sin precio válido (mark=%s spot=%s); se ignora", coin, mark, spot_mid)
            continue
        markets[coin] = Market(
            coin=coin,
            perp_sz_decimals=int(u["szDecimals"]),
            max_leverage=int(u.get("maxLeverage", 1)),
            mark_px=mark,
            oracle_px=_f(c.get("oraclePx"), mark),
            perp_mid=_f(c.get("midPx"), mark),
            funding_hourly=_f(c.get("funding")),
            perp_volume_usd=_f(c.get("dayNtlVlm")),
            open_interest=_f(c.get("openInterest")),
            spot_token=token,
            spot_pair=pair["name"],
            spot_asset=10000 + int(pair["index"]),
            spot_sz_decimals=int(base["szDecimals"]),
            spot_mid=spot_mid,
            spot_volume_usd=_f(sctx.get("dayNtlVlm")),
        )
    return markets

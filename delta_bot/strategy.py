"""Decisiones de la estrategia: cuándo entrar, cuándo salir y cuánto cuesta."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .config import Config
from .markets import HOURS_PER_YEAR, Market, slippage_vs_mid


@dataclass
class FundingStats:
    current: float          # tasa horaria de la hora en curso
    avg_24h: float
    avg_7d: float
    recent: list[float]     # últimas tasas liquidadas, en orden cronológico
    n_samples: int

    @property
    def conservative_hourly(self) -> float:
        """Lo peor entre la tasa actual y la media de 24 h: no se persigue un pico."""
        return min(self.current, self.avg_24h)


def _avg(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def compute_funding_stats(history: list[dict], current: float) -> FundingStats:
    rates = [float(h["fundingRate"]) for h in sorted(history, key=lambda h: h["time"])]
    return FundingStats(
        current=current,
        avg_24h=_avg(rates[-24:]),
        avg_7d=_avg(rates[-168:]),
        recent=rates[-48:],
        n_samples=len(rates),
    )


def round_trip_cost(cfg: Config, spot_slip: float, perp_slip: float) -> float:
    """Comisiones + deslizamiento de abrir y cerrar las dos patas, en fracción del nocional."""
    one_way = cfg.spot_taker_fee + cfg.perp_taker_fee + spot_slip + perp_slip
    return 2 * one_way


def notional_for_budget(cfg: Config, budget: float) -> float:
    """Nocional por pata que cabe en `budget` USDC con el apalancamiento configurado."""
    per_unit = (1 + cfg.spot_taker_fee + cfg.max_slippage_pct
                + 1 / cfg.perp_leverage + cfg.perp_taker_fee + cfg.max_slippage_pct)
    return budget / per_unit


def capital_split(cfg: Config, notional: float) -> tuple[float, float]:
    """USDC necesario en spot y en perps para un nocional dado."""
    spot_need = notional * (1 + cfg.spot_taker_fee + cfg.max_slippage_pct)
    perp_need = notional * (1 / cfg.perp_leverage + cfg.perp_taker_fee + cfg.max_slippage_pct)
    return spot_need, perp_need


@dataclass
class EntryEval:
    coin: str
    ok: bool
    reasons: list[str] = field(default_factory=list)
    est_hourly: float = 0.0
    est_apr: float = 0.0
    capital_apr: float = 0.0
    breakeven_hours: float = math.inf
    spot_slip: float = math.inf
    perp_slip: float = math.inf
    basis: float = 0.0
    notional: float = 0.0


def evaluate_entry(m: Market, stats: FundingStats, spot_book: dict, perp_book: dict,
                   notional: float, cfg: Config, now: float) -> EntryEval:
    reasons: list[str] = []
    est = stats.conservative_hourly
    est_apr = est * HOURS_PER_YEAR

    if stats.n_samples < cfg.min_history_hours:
        reasons.append(f"historial corto ({stats.n_samples} h)")
    if est_apr < cfg.entry_min_apr:
        reasons.append(f"funding estimado {est_apr:.1%} < {cfg.entry_min_apr:.0%}")
    if stats.avg_7d <= 0:
        reasons.append("funding medio de 7 días no positivo")
    if m.spot_volume_usd < cfg.min_spot_volume_usd:
        reasons.append(f"volumen spot bajo ({m.spot_volume_usd:,.0f} USD)")
    if abs(m.basis) > cfg.max_entry_basis_pct:
        reasons.append(f"spot y perp separados {m.basis:+.2%}")
    for name, book in (("spot", spot_book), ("perp", perp_book)):
        t = book.get("time")
        if t is not None and now - float(t) / 1000 > cfg.max_book_age_seconds:
            reasons.append(f"libro {name} desactualizado")

    spot_slip = slippage_vs_mid(spot_book, True, notional)
    perp_slip = slippage_vs_mid(perp_book, False, notional)
    if spot_slip > cfg.max_slippage_pct:
        reasons.append(f"deslizamiento spot {spot_slip:.3%}")
    if perp_slip > cfg.max_slippage_pct:
        reasons.append(f"deslizamiento perp {perp_slip:.3%}")

    breakeven = math.inf
    if math.isfinite(spot_slip) and math.isfinite(perp_slip) and est > 0:
        breakeven = round_trip_cost(cfg, max(spot_slip, 0), max(perp_slip, 0)) / est
    if breakeven > cfg.max_breakeven_hours:
        reasons.append(f"tarda {breakeven:.0f} h en cubrir comisiones")

    lev = cfg.perp_leverage
    return EntryEval(
        coin=m.coin, ok=not reasons, reasons=reasons, est_hourly=est, est_apr=est_apr,
        capital_apr=est_apr * lev / (lev + 1), breakeven_hours=breakeven,
        spot_slip=spot_slip, perp_slip=perp_slip, basis=m.basis, notional=notional,
    )


def should_exit(opened_at: float, stats: FundingStats, m: Market, cfg: Config, now: float,
                best_alt_apr: float | None = None) -> str | None:
    """Motivo para cerrar la posición, o None si hay que mantenerla."""
    held_h = (now - opened_at) / 3600
    neg = cfg.exit_negative_hours
    if (len(stats.recent) >= neg and all(r < 0 for r in stats.recent[-neg:])
            and stats.current < 0):
        return f"funding negativo {neg} h seguidas"
    if abs(m.basis) >= cfg.depeg_exit_pct:
        return f"spot y perp separados {m.basis:+.2%} (posible depeg)"
    if held_h >= cfg.min_hold_hours:
        window = stats.recent[-cfg.exit_lookback_hours:]
        if (window and _avg(window) * HOURS_PER_YEAR < cfg.exit_min_apr
                and stats.current * HOURS_PER_YEAR < cfg.exit_min_apr):
            return f"funding bajo ({_avg(window) * HOURS_PER_YEAR:.1%} anual)"
        cur_apr = stats.conservative_hourly * HOURS_PER_YEAR
        if best_alt_apr is not None and best_alt_apr - cur_apr >= cfg.rotate_min_apr_gain:
            return f"rotación: otra moneda paga {best_alt_apr:.0%} frente a {cur_apr:.0%}"
    return None

"""Simulador de la API /info de Hyperliquid con el mismo formato de respuesta que la real."""
from __future__ import annotations

from dataclasses import dataclass, field

from delta_bot.hl_api import ApiError

T0 = 1_767_225_600.0 + 30 * 60   # 2026-01-01 00:30 UTC (a mitad de hora)


class FakeClock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance_hours(self, h: float) -> None:
        self.t += h * 3600


@dataclass
class Perp:
    mark: float
    funding: float
    sz_decimals: int
    max_leverage: int
    volume: float = 500_000_000.0


@dataclass
class Spot:
    token: str
    token_index: int
    pair_index: int
    mid: float
    sz_decimals: int
    volume: float = 50_000_000.0


@dataclass
class FakeInfo:
    clock: FakeClock
    perps: dict = field(default_factory=dict)
    spots: dict = field(default_factory=dict)          # perp coin -> Spot
    history: dict = field(default_factory=dict)        # coin -> lista de tasas horarias (cronológica)
    level_usd: float = 100_000.0                       # profundidad por nivel del libro
    spread: float = 0.0002
    empty_books: set = field(default_factory=set)      # nombres de libro sin liquidez
    fail_books: set = field(default_factory=set)       # nombres de libro que dan error de API
    calls: list = field(default_factory=list)

    @classmethod
    def default(cls, clock: FakeClock, funding: float = 0.00004) -> "FakeInfo":
        fi = cls(clock)
        fi.perps = {
            "HYPE": Perp(40.0, funding, 2, 10),
            "BTC": Perp(90_000.0, funding / 4, 5, 40),
        }
        fi.spots = {
            "HYPE": Spot("HYPE", 150, 107, 40.0, 2),
            "BTC": Spot("UBTC", 197, 142, 90_000.0, 5),
        }
        for c in fi.perps:
            fi.history[c] = [fi.perps[c].funding] * 168
        return fi

    # --- ayudas para los tests ---
    def set_price(self, coin: str, px: float) -> None:
        self.perps[coin].mark = px
        self.spots[coin].mid = px

    def set_funding(self, coin: str, rate: float, hours_of_history: int = 0) -> None:
        self.perps[coin].funding = rate
        if hours_of_history:
            self.history[coin] = self.history[coin][hours_of_history:] + [rate] * hours_of_history

    # --- API ---
    def meta_and_ctxs(self):
        self.calls.append("meta")
        universe, ctxs = [], []
        for name, p in self.perps.items():
            universe.append({"name": name, "szDecimals": p.sz_decimals, "maxLeverage": p.max_leverage})
            ctxs.append({
                "funding": repr(p.funding), "markPx": repr(p.mark), "midPx": repr(p.mark),
                "oraclePx": repr(p.mark), "openInterest": "1000", "dayNtlVlm": repr(p.volume),
                "premium": "0.0", "prevDayPx": repr(p.mark), "impactPxs": [repr(p.mark), repr(p.mark)],
            })
        return [{"universe": universe, "marginTables": [], "collateralToken": 0}, ctxs]

    def spot_meta_and_ctxs(self):
        self.calls.append("spotmeta")
        tokens = [{"name": "USDC", "szDecimals": 8, "weiDecimals": 8, "index": 0,
                   "tokenId": "0x0", "isCanonical": True, "evmContract": None, "fullName": None}]
        universe, ctxs = [], []
        for s in self.spots.values():
            tokens.append({"name": s.token, "szDecimals": s.sz_decimals, "weiDecimals": 8,
                           "index": s.token_index, "tokenId": "0x1", "isCanonical": False,
                           "evmContract": None, "fullName": None})
            name = f"@{s.pair_index}"
            universe.append({"name": name, "tokens": [s.token_index, 0], "index": s.pair_index,
                             "isCanonical": False})
            ctxs.append({"coin": name, "markPx": repr(s.mid), "midPx": repr(s.mid),
                         "prevDayPx": repr(s.mid), "dayNtlVlm": repr(s.volume)})
        return [{"tokens": tokens, "universe": universe}, ctxs]

    def _mid_for(self, coin: str) -> float:
        if coin in self.perps:
            return self.perps[coin].mark
        for s in self.spots.values():
            if f"@{s.pair_index}" == coin:
                return s.mid
        raise ApiError(f"libro desconocido {coin}")

    def l2_book(self, coin: str):
        self.calls.append(f"book:{coin}")
        if coin in self.fail_books:
            raise ApiError("HTTP 500 en l2Book")
        t = int(self.clock() * 1000)
        if coin in self.empty_books:
            return {"coin": coin, "time": t, "levels": [[], []]}
        mid = self._mid_for(coin)
        bids, asks = [], []
        for i in range(10):
            off = self.spread / 2 + i * 0.0005
            bpx, apx = mid * (1 - off), mid * (1 + off)
            bids.append({"px": f"{bpx:.6f}", "sz": f"{self.level_usd / bpx:.8f}", "n": 1})
            asks.append({"px": f"{apx:.6f}", "sz": f"{self.level_usd / apx:.8f}", "n": 1})
        return {"coin": coin, "time": t, "levels": [bids, asks]}

    def funding_history(self, coin: str, start_ms: int, end_ms=None):
        self.calls.append(f"funding:{coin}")
        now_h = int(self.clock() // 3600) * 3600
        rates = self.history.get(coin, [])
        n = len(rates)
        return [{"coin": coin, "fundingRate": repr(r), "premium": "0.0",
                 "time": int((now_h - (n - 1 - i) * 3600) * 1000)} for i, r in enumerate(rates)]

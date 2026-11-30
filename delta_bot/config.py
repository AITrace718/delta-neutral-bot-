"""Configuración del bot. Todos los parámetros tienen un valor por defecto prudente."""
from __future__ import annotations

from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

MAINNET_URL = "https://api.hyperliquid.xyz"
TESTNET_URL = "https://api.hyperliquid-testnet.xyz"

# Moneda del perpetuo -> token spot equivalente en Hyperliquid.
# BTC/ETH/SOL en spot son los tokens "Unit" (UBTC, UETH, USOL).
DEFAULT_COINS = {"HYPE": "HYPE", "BTC": "UBTC", "ETH": "UETH", "SOL": "USOL"}

VALID_MODES = ("paper", "testnet", "live")


class ConfigError(ValueError):
    pass


@dataclass
class Config:
    # --- modo ---
    mode: str = "paper"                 # paper | testnet | live
    paper_data_network: str = "mainnet"  # de dónde lee precios el modo paper
    api_url: str = ""                   # solo lecturas; vacío = API oficial (recomendado)

    # --- capital ---
    capital_usd: float = 1000.0         # máximo que el bot usa de la cuenta
    max_positions: int = 1              # monedas a la vez
    max_position_usd: float = 50_000.0  # tope de nocional por posición
    min_position_usd: float = 50.0      # por debajo no compensa abrir
    perp_leverage: int = 2              # apalancamiento del short (1-5)
    cash_buffer_pct: float = 0.03       # USDC que se deja libre para comisiones y ajustes
    coins: dict = field(default_factory=lambda: dict(DEFAULT_COINS))
    quote_token: str = "USDC"

    # --- entrada ---
    entry_min_apr: float = 0.15         # funding anualizado mínimo (estimación conservadora)
    max_breakeven_hours: float = 72.0   # horas máximas para recuperar comisiones de ida y vuelta
    min_history_hours: int = 48         # horas de historial de funding exigidas
    min_spot_volume_usd: float = 500_000.0
    max_slippage_pct: float = 0.002     # deslizamiento máximo por pata frente al mid
    max_entry_basis_pct: float = 0.005  # diferencia máxima perp/spot para entrar

    # --- salida ---
    exit_min_apr: float = 0.03          # si la media reciente cae por debajo, se cierra
    exit_lookback_hours: int = 6
    exit_negative_hours: int = 3        # horas seguidas de funding negativo -> salir
    min_hold_hours: float = 24.0        # no rotar ni cerrar por funding bajo antes de esto
    rotate_min_apr_gain: float = 0.25   # mejora de APR necesaria para cambiar de moneda
    depeg_exit_pct: float = 0.03        # spot y perp separados más de esto -> salir

    # --- riesgo ---
    min_liq_distance: float = 0.25      # distancia mínima al precio de liquidación del short
    delever_fraction: float = 0.25      # fracción que se reduce en cada paso de protección
    delta_tolerance_pct: float = 0.02   # desequilibrio tolerado entre patas
    max_drawdown_pct: float = 0.05      # caída desde el máximo -> cerrar todo y parar
    max_consecutive_errors: int = 5     # errores seguidos -> no abrir nada nuevo
    max_book_age_seconds: float = 120.0

    # --- ejecución ---
    chunk_usd: float = 500.0            # tamaño de cada trozo al entrar y salir
    emergency_slippage_pct: float = 0.01
    loop_seconds: float = 60.0
    funding_cache_seconds: float = 900.0
    spot_taker_fee: float = 0.0007      # nivel base de Hyperliquid
    perp_taker_fee: float = 0.00045

    # --- panel web ---
    # Webs que pueden usar el panel desde otra dirección, p. ej. la PWA en GitHub Pages:
    # ["https://tu-usuario.github.io"]. Vacío = solo la app que sirve el propio bot.
    panel_allowed_origins: list = field(default_factory=list)

    # --- ficheros ---
    state_file: str = "state.json"
    log_file: str = "bot.log"
    equity_csv: str = "equity.csv"

    # ------------------------------------------------------------------
    @property
    def data_url(self) -> str:
        if self.mode == "testnet":
            return TESTNET_URL
        if self.mode == "live":
            return MAINNET_URL
        return TESTNET_URL if self.paper_data_network == "testnet" else MAINNET_URL

    @property
    def info_url(self) -> str:
        """URL para leer datos. Las órdenes van siempre a la API oficial (data_url)."""
        return self.api_url or self.data_url

    @property
    def hedge_slippage_steps(self) -> list[float]:
        """Deslizamientos crecientes para la pata de cobertura (la que no puede fallar)."""
        steps = [self.max_slippage_pct, self.max_slippage_pct * 2, self.emergency_slippage_pct]
        return sorted(set(steps))

    def validate(self) -> "Config":
        def need(cond: bool, msg: str) -> None:
            if not cond:
                raise ConfigError(msg)

        need(self.mode in VALID_MODES, f"mode debe ser uno de {VALID_MODES}")
        need(self.paper_data_network in ("mainnet", "testnet"), "paper_data_network: mainnet o testnet")
        need(self.capital_usd > 0, "capital_usd debe ser > 0")
        need(1 <= self.max_positions <= 10, "max_positions entre 1 y 10")
        need(1 <= int(self.perp_leverage) <= 5, "perp_leverage entre 1 y 5")
        need(self.min_position_usd >= 20, "min_position_usd >= 20 (mínimo de orden 10 USD)")
        need(self.chunk_usd >= 50, "chunk_usd >= 50")
        need(isinstance(self.coins, dict) and self.coins, "coins no puede estar vacío")
        need(len(set(self.coins.values())) == len(self.coins), "coins: cada token spot solo una vez")
        need(isinstance(self.panel_allowed_origins, list), "panel_allowed_origins debe ser una lista")
        for pct_name in (
            "cash_buffer_pct", "max_slippage_pct", "max_entry_basis_pct", "depeg_exit_pct",
            "min_liq_distance", "delever_fraction", "delta_tolerance_pct", "max_drawdown_pct",
            "emergency_slippage_pct", "spot_taker_fee", "perp_taker_fee",
        ):
            v = getattr(self, pct_name)
            need(0 < v < 1, f"{pct_name} debe estar entre 0 y 1 (es una fracción, 0.02 = 2%)")
        need(self.emergency_slippage_pct >= self.max_slippage_pct,
             "emergency_slippage_pct debe ser >= max_slippage_pct")
        need(self.exit_min_apr < self.entry_min_apr, "exit_min_apr debe ser menor que entry_min_apr")
        need(self.exit_negative_hours >= 1 and self.exit_lookback_hours >= 1, "horas de salida >= 1")
        need(self.loop_seconds >= 5, "loop_seconds >= 5")
        need(self.min_liq_distance < 0.5, "min_liq_distance < 0.5 o el bot se desapalancaría siempre")
        self.perp_leverage = int(self.perp_leverage)
        return self


def load_config(path: str | Path | None) -> Config:
    if path is None:
        return Config().validate()
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"No existe el fichero de configuración {p}")
    raw: dict[str, Any] = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    known = {f.name for f in fields(Config)}
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"Claves desconocidas en {p}: {sorted(unknown)}")
    return Config(**raw).validate()

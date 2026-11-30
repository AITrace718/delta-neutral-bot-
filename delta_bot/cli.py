"""Línea de comandos: scan, run, status, close-all, reset-halt."""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .bot import Bot
from .config import Config, ConfigError, load_config
from .executors import Executor, LiveExecutor, PaperExecutor
from .hl_api import InfoClient
from .markets import HOURS_PER_YEAR
from .notify import Notifier
from .state import BotState, StateStore

log = logging.getLogger("delta_bot")


def _mode_path(name: str, mode: str) -> str:
    """state.json -> state.paper.json: cada modo tiene su propio estado y nunca se mezclan."""
    p = Path(name)
    return str(p.with_name(f"{p.stem}.{mode}{p.suffix}"))


def setup_logging(cfg: Config, verbose: bool = False) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)-8s %(message)s", "%Y-%m-%d %H:%M:%S")
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    log.handlers.clear()
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    fh = RotatingFileHandler(cfg.log_file, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)


def make_executor(cfg: Config, info: InfoClient, state: BotState) -> Executor:
    if cfg.mode == "paper":
        return PaperExecutor(cfg, info, time.time(), state.paper)
    secret = os.environ.get("HL_SECRET_KEY")
    addr = os.environ.get("HL_ACCOUNT_ADDRESS")
    if not secret or not addr:
        raise SystemExit("Faltan HL_SECRET_KEY y HL_ACCOUNT_ADDRESS en el fichero .env (ver .env.example)")
    return LiveExecutor(cfg, info, secret, addr, cfg.data_url)


def _require_live_confirmation(cfg: Config, args) -> None:
    if cfg.mode == "live" and not getattr(args, "confirm_live", False):
        raise SystemExit(
            "Modo LIVE: opera con dinero real. Repite el comando añadiendo --confirm-live si estás seguro."
        )


def cmd_scan(cfg: Config, info: InfoClient) -> None:
    now = time.time()
    bot = Bot(cfg, info, PaperExecutor(cfg, info, now), StateStore(os.devnull), state=BotState())
    markets = bot.load_markets()
    evals = bot.evaluate_candidates(markets, cfg.capital_usd, now, full=True)
    notional = bot.planned_notional(cfg.capital_usd)
    print(f"\nOportunidades para {notional:,.0f} USD por pata (capital {cfg.capital_usd:,.0f}, "
          f"apalancamiento {cfg.perp_leverage}x)\n")
    hdr = f"{'Moneda':<7}{'Ahora':>9}{'24 h':>9}{'7 d':>9}{'Base':>9}{'Desl.':>9}{'Equil.':>9}  Veredicto"
    print(hdr)
    print("-" * len(hdr) + "-" * 30)
    for ev in evals:
        m = markets[ev.coin]
        stats = bot.funding_stats(m, now)
        slip = max(ev.spot_slip, ev.perp_slip)
        slip_s = f"{slip:.2%}" if slip != float("inf") else "sin liq"
        be = f"{ev.breakeven_hours:.0f} h" if ev.breakeven_hours != float("inf") else "nunca"
        verdict = "ENTRARÍA" if ev.ok else "no: " + "; ".join(ev.reasons)
        print(f"{ev.coin:<7}{stats.current * HOURS_PER_YEAR:>9.1%}{stats.avg_24h * HOURS_PER_YEAR:>9.1%}"
              f"{stats.avg_7d * HOURS_PER_YEAR:>9.1%}{m.basis:>9.2%}{slip_s:>9}{be:>9}  {verdict}")
    print("\nFunding anualizado sobre el nocional. Sobre tu capital rinde ~"
          f"{cfg.perp_leverage / (cfg.perp_leverage + 1):.0%} de esa cifra (parte va a margen).\n")


def cmd_status(cfg: Config, info: InfoClient, store: StateStore) -> None:
    state = store.load()
    ex = make_executor(cfg, info, state)
    bot = Bot(cfg, info, ex, store, state=state)
    now = time.time()
    markets = bot.load_markets()
    if ex.is_paper:
        ex.markets = markets   # solo precios: consultar el estado no debe avanzar la simulación
    acct = ex.account()
    eq = bot.equity(acct, markets)
    print(f"\nModo: {cfg.mode.upper()}   Estado: {'DETENIDO - ' + str(state.halt_reason) if state.halted else 'activo'}")
    print(f"Capital actual: {eq:,.2f} USD   Máximo: {state.peak_equity:,.2f} USD")
    if state.initial_equity and state.started_at:
        days = max((now - state.started_at) / 86400, 1e-9)
        ret = eq / state.initial_equity - 1
        print(f"Desde el inicio ({days:.1f} días): {ret:+.3%}  ->  {ret * 365 / days:+.1%} anualizado")
    if ex.is_paper:
        print(f"[paper] funding cobrado {ex.total_funding:+,.2f} USD · comisiones {ex.total_fees:,.2f} USD"
              f" · liquidaciones {ex.liquidations}")
    print(f"USDC spot {acct.usdc_spot:,.2f} · cuenta perps {acct.perp_value:,.2f} "
          f"(libre {acct.perp_withdrawable:,.2f})")
    if not state.positions:
        print("Sin posiciones abiertas.\n")
        return
    print("\nPosiciones:")
    for coin, p in state.positions.items():
        m = markets.get(coin)
        if m is None:
            print(f"  {coin}: sin datos de mercado")
            continue
        spot = acct.spot.get(m.spot_token, 0.0)
        pos = acct.positions.get(coin)
        szi = pos.szi if pos else 0.0
        liq = f"{(pos.liq_px - m.mark_px) / m.mark_px:.1%}" if pos and pos.liq_px else "-"
        held = (now - p.get("opened_at", now)) / 3600
        print(f"  {coin} [{p.get('status')}] {held:.1f} h · spot {spot:.6g} {m.spot_token} · perp {szi:+.6g}"
              f" · delta {(spot + szi) * m.mark_px:+.2f} USD · funding ahora {m.funding_apr:.1%}"
              f" · distancia a liquidación {liq}")
    print()


def cmd_serve(cfg: Config, info: InfoClient, store: StateStore, host: str, port: int,
              allow_origin: list[str] | None = None) -> None:
    from .server import BotRunner, PanelServer, load_or_create_token, normalize_origin

    origins = list(cfg.panel_allowed_origins) + list(allow_origin or [])
    try:
        origins = sorted({normalize_origin(o) for o in origins})
    except ValueError as e:
        raise SystemExit(f"--allow-origin: {e}")

    state = store.load()
    bot = Bot(cfg, info, make_executor(cfg, info, state), store, Notifier(), state=state)
    env_token = os.environ.get("PANEL_TOKEN")
    token = load_or_create_token(Path("panel_token.txt"), env_token)
    runner = BotRunner(bot)
    server = PanelServer(runner, token, host, port, bot.equity_log.path, origins)
    runner.start()
    shown = "localhost" if host in ("127.0.0.1", "localhost") else host
    print(f"\nPanel: http://{shown}:{server.port}")
    print(f"Token: {token}" + ("   (de la variable PANEL_TOKEN)" if env_token else "   (también en panel_token.txt)"))
    if origins:
        print("Webs autorizadas a usar el panel: " + ", ".join(origins))
    if host not in ("127.0.0.1", "localhost", "::1"):
        print("Aviso: el panel escucha en la red sin HTTPS. Usa Tailscale (ver README) para el móvil.")
    print("Ctrl+C para parar el bot (las posiciones siguen abiertas y cubiertas).\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nParando...")
    finally:
        server.shutdown()
        runner.shutdown()
        print("Bot parado. Para cerrar posiciones: python -m delta_bot close-all")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m delta_bot",
                                description="Bot delta neutral de arbitraje de funding en Hyperliquid")
    p.add_argument("-c", "--config", default="config.yaml", help="fichero de configuración")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan", help="muestra las oportunidades actuales sin operar")
    r = sub.add_parser("run", help="arranca el bot")
    r.add_argument("--once", action="store_true", help="un solo ciclo y salir")
    r.add_argument("--confirm-live", action="store_true")
    sub.add_parser("status", help="capital, PnL y posiciones")
    c = sub.add_parser("close-all", help="cierra todas las posiciones del bot")
    c.add_argument("--confirm-live", action="store_true")
    sub.add_parser("reset-halt", help="reanuda tras una parada por drawdown o STOP")
    sv = sub.add_parser("serve", help="arranca el bot con el panel web (PWA)")
    sv.add_argument("--host", default="127.0.0.1",
                    help="127.0.0.1 = solo este equipo (por defecto). Usa Tailscale para el móvil")
    sv.add_argument("--port", type=int, default=8080)
    sv.add_argument("--allow-origin", action="append", default=[], metavar="URL",
                    help="web que puede usar el panel, p. ej. https://tu-usuario.github.io (repetible)")
    sv.add_argument("--confirm-live", action="store_true")
    args = p.parse_args(argv)

    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass

    try:
        if args.config == "config.yaml" and not Path(args.config).exists():
            print("Aviso: no hay config.yaml; se usan los valores por defecto (modo paper).")
            cfg = load_config(None)
        else:
            cfg = load_config(args.config)
    except ConfigError as e:
        raise SystemExit(f"Error de configuración: {e}")

    cfg.state_file = _mode_path(cfg.state_file, cfg.mode)
    cfg.equity_csv = _mode_path(cfg.equity_csv, cfg.mode)
    cfg.log_file = _mode_path(cfg.log_file, cfg.mode)
    setup_logging(cfg, args.verbose)
    info = InfoClient(cfg.info_url)
    store = StateStore(cfg.state_file)

    if args.cmd == "scan":
        cmd_scan(cfg, info)
    elif args.cmd == "status":
        cmd_status(cfg, info, store)
    elif args.cmd == "reset-halt":
        state = store.load()
        state.halted, state.halt_reason, state.peak_equity = False, None, 0.0
        store.save(state)
        stop = Path("STOP")
        if stop.exists():
            stop.unlink()
        print("Bot reactivado. El máximo de capital se recalcula en el próximo ciclo.")
    elif args.cmd == "run":
        _require_live_confirmation(cfg, args)
        state = store.load()
        bot = Bot(cfg, info, make_executor(cfg, info, state), store, Notifier(), state=state)
        try:
            bot.run(once=args.once)
        except KeyboardInterrupt:
            bot._save()
            print("\nParado a mano. Las posiciones siguen abiertas y cubiertas; "
                  "para cerrarlas: python -m delta_bot close-all")
    elif args.cmd == "serve":
        _require_live_confirmation(cfg, args)
        cmd_serve(cfg, info, store, args.host, args.port, args.allow_origin)
    elif args.cmd == "close-all":
        _require_live_confirmation(cfg, args)
        state = store.load()
        ex = make_executor(cfg, info, state)
        bot = Bot(cfg, info, ex, store, Notifier(), state=state)
        now = time.time()
        markets = bot.load_markets()
        ex.on_tick(markets, now)
        bot.close_all("cierre manual", now, include_untracked=True)
        bot._save()
        print("Hecho. Revisa el resultado con: python -m delta_bot status")


if __name__ == "__main__":
    main()

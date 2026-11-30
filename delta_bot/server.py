"""Panel web (PWA): el bot corre en un hilo y un servidor HTTP sirve la app y una API JSON.

Diseño:
- Todo lo que cambia el estado del bot (cerrar, reactivar) se ejecuta en el hilo del bot,
  a través de una cola de órdenes. Nunca hay dos hilos operando a la vez.
- La API solo responde a quien envía el token (cabecera Authorization: Bearer ...).
- Sin dependencias nuevas: solo la biblioteca estándar de Python.
"""
from __future__ import annotations

import csv
import hmac
import json
import logging
import mimetypes
import queue
import secrets
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .bot import Bot

log = logging.getLogger("delta_bot.server")

WEB_DIR = Path(__file__).parent / "web"
STATIC = {
    "/": "index.html",
    "/index.html": "index.html",
    "/app.js": "app.js",
    "/demo.js": "demo.js",
    "/styles.css": "styles.css",
    "/sw.js": "sw.js",
    "/manifest.webmanifest": "manifest.webmanifest",
    "/icons/icon-192.png": "icons/icon-192.png",
    "/icons/icon-512.png": "icons/icon-512.png",
    "/icons/icon-maskable-512.png": "icons/icon-maskable-512.png",
    "/icons/apple-touch-icon.png": "icons/apple-touch-icon.png",
    "/icons/favicon.svg": "icons/favicon.svg",
}
TYPES = {".webmanifest": "application/manifest+json", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".html": "text/html; charset=utf-8",
         ".svg": "image/svg+xml", ".png": "image/png"}
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; manifest-src 'self'; worker-src 'self'; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'none'")
RANGES = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400, "all": None}


def _clean(x):
    """JSON estricto: NaN e infinito pasan a null."""
    if isinstance(x, float):
        return x if x == x and x not in (float("inf"), float("-inf")) else None
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    return x


def load_or_create_token(path: Path, env_token: str | None = None) -> str:
    """Token del panel: el de la variable PANEL_TOKEN o uno aleatorio guardado en disco."""
    if env_token:
        return env_token.strip()
    if path.exists():
        tok = path.read_text(encoding="utf-8").strip()
        if len(tok) >= 16:
            return tok
    tok = secrets.token_urlsafe(24)
    path.write_text(tok + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return tok


def read_equity(path: Path, range_key: str, now: float, max_points: int = 400) -> list[list[float]]:
    """Lee equity.csv y devuelve [[t_ms, capital], ...] reducido a `max_points`."""
    if not path.exists():
        return []
    span = RANGES.get(range_key, RANGES["7d"])
    since = now - span if span else 0
    pts: list[list[float]] = []
    with path.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            try:
                t = datetime.strptime(row["time_utc"], "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=timezone.utc).timestamp()
                if t >= since:
                    pts.append([t * 1000, float(row["equity"])])
            except (KeyError, ValueError):
                continue
    if len(pts) > max_points:
        step = len(pts) / max_points
        pts = [pts[int(i * step)] for i in range(max_points - 1)] + [pts[-1]]
    return pts


class BotRunner:
    """Ejecuta el bot en su propio hilo y atiende las órdenes del panel entre ciclos."""

    def __init__(self, bot: Bot):
        self.bot = bot
        self.commands: queue.Queue[str] = queue.Queue()
        self.wake = threading.Event()
        self._stop = threading.Event()
        self._snap: dict = {"ready": False}
        self._lock = threading.Lock()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self._loop, name="bot", daemon=True)
        self.thread.start()

    def shutdown(self, timeout: float = 30) -> None:
        self._stop.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout)

    def submit(self, cmd: str) -> None:
        self.commands.put(cmd)
        self.wake.set()

    def snapshot(self) -> dict:
        with self._lock:
            snap = dict(self._snap)
        snap["paused"] = self.bot.paused        # siempre al día, aunque el ciclo no haya corrido
        snap["pending_commands"] = self.commands.qsize()
        return snap

    def _refresh(self) -> None:
        try:
            snap = self.bot.snapshot()
            snap["ready"] = True
        except Exception as e:  # noqa: BLE001
            log.exception("No se pudo generar el estado del panel")
            with self._lock:
                snap = dict(self._snap)
            snap["snapshot_error"] = str(e)
        with self._lock:
            self._snap = snap

    def _drain(self) -> None:
        while True:
            try:
                cmd = self.commands.get_nowait()
            except queue.Empty:
                return
            try:
                if cmd == "close_all":
                    self.bot.set_paused(True)   # si no, volvería a entrar en el siguiente ciclo
                    now = self.bot.clock()
                    self.bot.ex.on_tick(self.bot.load_markets(), now)
                    self.bot.close_all("cierre desde el panel", now, include_untracked=True)
                    self.bot._save()
                elif cmd == "reset_halt":
                    self.bot.reset_halt()
                elif cmd == "refresh":
                    pass
            except Exception as e:  # noqa: BLE001
                log.exception("Error ejecutando %s", cmd)
                self.bot.notify.critical(f"No se pudo ejecutar '{cmd}' desde el panel: {e}")
            self._refresh()

    def _loop(self) -> None:
        cfg = self.bot.cfg
        self.bot.notify.event(
            f"Bot iniciado con panel en modo {cfg.mode.upper()} · capital {cfg.capital_usd:,.0f} USD"
        )
        while not self._stop.is_set():
            self._drain()
            if self._stop.is_set():
                break
            self.bot.step()
            self._refresh()
            self.wake.wait(cfg.loop_seconds)
            self.wake.clear()
        try:
            self.bot._save()
        except Exception:  # noqa: BLE001
            log.exception("No se pudo guardar el estado al salir")


def normalize_origin(origin: str) -> str:
    """'https://aitrace718.github.io/' -> 'https://aitrace718.github.io' (un origen no lleva ruta)."""
    o = origin.strip().rstrip("/")
    parts = urlsplit(o)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.path not in ("", "/"):
        raise ValueError(f"origen no válido: {origin!r} (ejemplo: https://tu-usuario.github.io)")
    return f"{parts.scheme}://{parts.netloc}".lower()


def make_handler(runner: BotRunner, token: str, equity_path: Path, allowed_origins: frozenset[str] = frozenset()):
    bot = runner.bot
    live = bot.cfg.mode == "live"

    class Handler(BaseHTTPRequestHandler):
        server_version = "DeltaBot"
        sys_version = ""

        def log_message(self, fmt, *args):  # noqa: D401 - silencia el log por petición
            log.debug("%s %s", self.address_string(), fmt % args)

        # ---------- utilidades ----------
        def _cors_origin(self) -> str | None:
            """Origen permitido de esta petición (la app en GitHub Pages), o None."""
            origin = (self.headers.get("Origin") or "").lower()
            return origin if origin and origin in allowed_origins else None

        def _cors_headers(self) -> None:
            origin = self._cors_origin()
            if origin and urlsplit(self.path).path.startswith("/api/"):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")

        def _headers(self, status: int, ctype: str, length: int, cache: str = "no-store") -> None:
            self.send_response(status)
            self._cors_headers()
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", CSP)
            self.end_headers()

        def _json(self, status: int, data) -> None:
            body = json.dumps(_clean(data), ensure_ascii=False, allow_nan=False).encode("utf-8")
            self._headers(status, "application/json; charset=utf-8", len(body))
            self.wfile.write(body)

        def _authorized(self) -> bool:
            got = self.headers.get("Authorization", "")
            ok = got.startswith("Bearer ") and hmac.compare_digest(got[7:].strip().encode(), token.encode())
            if not ok:
                time.sleep(0.5)   # frena intentos de adivinar el token
                self._json(401, {"error": "Token incorrecto o ausente"})
            return ok

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            if n > 10_000:
                raise ValueError("cuerpo demasiado grande")
            data = json.loads(self.rfile.read(n) or b"{}")
            return data if isinstance(data, dict) else {}

        # ---------- GET ----------
        def do_GET(self):  # noqa: N802
            url = urlsplit(self.path)
            if url.path.startswith("/api/"):
                if not self._authorized():
                    return
                if url.path == "/api/status":
                    return self._json(200, runner.snapshot())
                if url.path == "/api/equity":
                    rng = parse_qs(url.query).get("range", ["7d"])[0]
                    snap = runner.snapshot()
                    return self._json(200, {"range": rng, "points": read_equity(equity_path, rng, time.time()),
                                            "peak": snap.get("peak_equity"), "now_equity": snap.get("equity")})
                if url.path == "/api/events":
                    evs = list(bot.notify.events)[-100:]
                    return self._json(200, {"events": list(reversed(evs))})
                return self._json(404, {"error": "No existe"})

            rel = STATIC.get(url.path)
            if rel is None:
                return self._json(404, {"error": "No existe"})
            f = WEB_DIR / rel
            if not f.is_file():
                return self._json(404, {"error": "Falta el fichero de la app"})
            data = f.read_bytes()
            ctype = TYPES.get(f.suffix) or mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            cache = "no-cache" if f.suffix in (".html", ".js", ".webmanifest", ".css") else "max-age=86400"
            self._headers(200, ctype, len(data), cache)
            self.wfile.write(data)

        # ---------- CORS: consulta previa del navegador ----------
        def do_OPTIONS(self):  # noqa: N802
            origin = self._cors_origin()
            if not origin or not urlsplit(self.path).path.startswith("/api/"):
                self.send_response(403)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Max-Age", "600")
            if self.headers.get("Access-Control-Request-Private-Network") == "true":
                self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Content-Length", "0")
            self.end_headers()

        # ---------- POST ----------
        def do_POST(self):  # noqa: N802
            url = urlsplit(self.path)
            if not url.path.startswith("/api/"):
                return self._json(404, {"error": "No existe"})
            if not self._authorized():
                return
            try:
                body = self._body()
            except (ValueError, json.JSONDecodeError):
                return self._json(400, {"error": "Petición mal formada"})

            if url.path == "/api/login":
                return self._json(200, {"ok": True, "mode": bot.cfg.mode})
            if url.path == "/api/pause":
                bot.set_paused(True)
                runner.submit("refresh")
                return self._json(200, {"ok": True, "paused": True})
            if url.path == "/api/resume":
                bot.set_paused(False)
                runner.submit("refresh")
                return self._json(200, {"ok": True, "paused": False})
            if url.path == "/api/close-all":
                if live and body.get("confirm") is not True:
                    return self._json(400, {"error": "En modo real hay que confirmar el cierre"})
                runner.submit("close_all")
                return self._json(202, {"ok": True, "queued": "close_all"})
            if url.path == "/api/reset-halt":
                runner.submit("reset_halt")
                return self._json(202, {"ok": True, "queued": "reset_halt"})
            return self._json(404, {"error": "No existe"})

    return Handler


class PanelServer:
    def __init__(self, runner: BotRunner, token: str, host: str, port: int, equity_path: Path,
                 allowed_origins: list[str] | None = None):
        self.runner = runner
        self.allowed_origins = frozenset(normalize_origin(o) for o in (allowed_origins or []))
        self.httpd = ThreadingHTTPServer(
            (host, port), make_handler(runner, token, equity_path, self.allowed_origins))
        self.httpd.daemon_threads = True

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    def serve_forever(self) -> None:
        self.httpd.serve_forever(poll_interval=0.5)

    def start_in_thread(self) -> threading.Thread:
        t = threading.Thread(target=self.serve_forever, name="panel", daemon=True)
        t.start()
        return t

    def shutdown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

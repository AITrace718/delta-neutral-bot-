"""Servidor del panel: autenticación, acciones, ficheros de la app y API."""
import stat
import time

import pytest
import requests

from delta_bot.bot import Bot
from delta_bot.config import Config
from delta_bot.executors import PaperExecutor
from delta_bot.notify import Notifier
from delta_bot.server import BotRunner, PanelServer, load_or_create_token, read_equity
from delta_bot.state import StateStore

from .fakes import FakeClock, FakeInfo

TOKEN = "t" * 32


def wait_for(cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def panel(tmp_path, request):
    mode = getattr(request, "param", "paper")
    clock = FakeClock(time.time())
    fi = FakeInfo.default(clock)
    cfg = Config(mode=mode, state_file=str(tmp_path / "s.json"), equity_csv="equity.csv").validate()
    bot = Bot(cfg, fi, PaperExecutor(cfg, fi, clock()), StateStore(cfg.state_file), Notifier(),
              clock=clock, workdir=tmp_path)
    runner = BotRunner(bot)
    server = PanelServer(runner, TOKEN, "127.0.0.1", 0, bot.equity_log.path)
    server.start_in_thread()
    runner.start()
    s = requests.Session()
    s.trust_env = False
    base = f"http://127.0.0.1:{server.port}"
    auth = {"Authorization": f"Bearer {TOKEN}"}
    assert wait_for(lambda: s.get(base + "/api/status", headers=auth).json().get("ready"))
    yield s, base, auth, bot, tmp_path
    server.shutdown()
    runner.shutdown()


def test_static_files_and_security_headers(panel):
    s, base, auth, *_ = panel
    r = s.get(base + "/")
    assert r.status_code == 200 and "text/html" in r.headers["Content-Type"]
    assert "default-src 'self'" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Frame-Options"] == "DENY"
    assert s.get(base + "/app.js").headers["Content-Type"].startswith("text/javascript")
    assert s.get(base + "/manifest.webmanifest").headers["Content-Type"] == "application/manifest+json"
    assert s.get(base + "/icons/icon-512.png").headers["Content-Type"] == "image/png"
    for bad in ("/../bot.py", "/delta_bot/bot.py", "/%2e%2e/config.py", "/state.json", "/panel_token.txt"):
        assert s.get(base + bad).status_code == 404


def test_api_requires_token(panel):
    s, base, auth, *_ = panel
    assert s.get(base + "/api/status").status_code == 401
    assert s.get(base + "/api/status", headers={"Authorization": "Bearer otro"}).status_code == 401
    assert s.post(base + "/api/close-all").status_code == 401
    assert s.post(base + "/api/login", headers=auth).json()["ok"] is True


def test_status_shows_open_position(panel):
    s, base, auth, *_ = panel
    snap = s.get(base + "/api/status", headers=auth).json()
    assert snap["mode"] == "paper" and snap["equity"] > 900
    assert [p["coin"] for p in snap["positions"]] == ["HYPE"]
    p = snap["positions"][0]
    assert abs(p["delta_usd"]) < 15 and p["liq_distance"] > 0.3
    assert any(o["coin"] == "BTC" for o in snap["opportunities"])
    assert snap["limits"]["max_drawdown_pct"] == 0.05


def test_events_and_equity(panel):
    s, base, auth, *_ = panel
    evs = s.get(base + "/api/events", headers=auth).json()["events"]
    assert any("Bot iniciado" in e["msg"] for e in evs)
    assert evs[0]["t"] >= evs[-1]["t"]          # lo más reciente primero
    eq = s.get(base + "/api/equity?range=24h", headers=auth).json()
    assert len(eq["points"]) >= 1


def test_pause_resume(panel):
    s, base, auth, bot, tmp = panel
    assert s.post(base + "/api/pause", headers=auth).json()["paused"] is True
    assert (tmp / "PAUSE").exists() and s.get(base + "/api/status", headers=auth).json()["paused"]
    s.post(base + "/api/resume", headers=auth)
    assert not (tmp / "PAUSE").exists()


def test_close_all_closes_and_pauses(panel):
    s, base, auth, bot, tmp = panel
    r = s.post(base + "/api/close-all", headers=auth, json={"confirm": True})
    assert r.status_code == 202
    assert wait_for(lambda: s.get(base + "/api/status", headers=auth).json()["positions"] == [])
    assert (tmp / "PAUSE").exists()          # no vuelve a entrar en el siguiente ciclo


@pytest.mark.parametrize("panel", ["live"], indirect=True)
def test_live_close_all_needs_confirmation(panel):
    s, base, auth, *_ = panel
    assert s.post(base + "/api/close-all", headers=auth, json={}).status_code == 400


def test_reset_halt_from_panel(panel):
    s, base, auth, bot, tmp = panel
    (tmp / "STOP").write_text("")
    bot_runner_wake = s.post(base + "/api/pause", headers=auth)   # despierta el ciclo
    assert bot_runner_wake.ok
    assert wait_for(lambda: s.get(base + "/api/status", headers=auth).json()["halted"], 15)
    s.post(base + "/api/reset-halt", headers=auth)
    assert wait_for(lambda: not s.get(base + "/api/status", headers=auth).json()["halted"], 15)
    assert not (tmp / "STOP").exists()


def test_bad_bodies_are_rejected(panel):
    s, base, auth, *_ = panel
    r = s.post(base + "/api/pause", headers={**auth, "Content-Type": "application/json"}, data="{nope")
    assert r.status_code == 400
    assert s.post(base + "/api/unknown", headers=auth).status_code == 404


def test_token_file(tmp_path):
    p = tmp_path / "panel_token.txt"
    t1 = load_or_create_token(p)
    assert len(t1) >= 24 and load_or_create_token(p) == t1
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert load_or_create_token(p, "desde-entorno") == "desde-entorno"


def test_read_equity_downsamples(tmp_path):
    p = tmp_path / "e.csv"
    now = time.time()
    rows = ["time_utc,equity,peak,positions,est_apr"]
    from datetime import datetime, timezone
    for i in range(2000):
        t = now - (2000 - i) * 300
        rows.append(f"{datetime.fromtimestamp(t, tz=timezone.utc):%Y-%m-%d %H:%M:%S},{1000 + i * 0.01},0,,0")
    p.write_text("\n".join(rows) + "\n")
    pts = read_equity(p, "30d", now, max_points=100)
    assert len(pts) == 100 and pts[-1][1] == pytest.approx(1000 + 1999 * 0.01)
    assert 287 <= len(read_equity(p, "24h", now)) <= 289   # 24 h a 5 min, con el borde truncado a segundos


@pytest.fixture
def cors_panel(tmp_path):
    clock = FakeClock(time.time())
    fi = FakeInfo.default(clock)
    cfg = Config(state_file=str(tmp_path / "s.json"), equity_csv="equity.csv").validate()
    bot = Bot(cfg, fi, PaperExecutor(cfg, fi, clock()), StateStore(cfg.state_file), Notifier(),
              clock=clock, workdir=tmp_path)
    runner = BotRunner(bot)
    server = PanelServer(runner, TOKEN, "127.0.0.1", 0, bot.equity_log.path,
                         allowed_origins=["https://AITrace718.github.io/"])
    server.start_in_thread()
    runner.start()
    s = requests.Session()
    s.trust_env = False
    base = f"http://127.0.0.1:{server.port}"
    assert wait_for(lambda: s.get(base + "/api/status", headers={"Authorization": f"Bearer {TOKEN}"}).json().get("ready"))
    yield s, base
    server.shutdown()
    runner.shutdown()


def test_cors_preflight_and_requests(cors_panel):
    s, base = cors_panel
    good = "https://aitrace718.github.io"
    pre = s.options(base + "/api/status", headers={
        "Origin": good, "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization", "Access-Control-Request-Private-Network": "true"})
    assert pre.status_code == 204
    assert pre.headers["Access-Control-Allow-Origin"] == good
    assert "Authorization" in pre.headers["Access-Control-Allow-Headers"]
    assert pre.headers["Access-Control-Allow-Private-Network"] == "true"
    r = s.get(base + "/api/status", headers={"Origin": good, "Authorization": f"Bearer {TOKEN}"})
    assert r.ok and r.headers["Access-Control-Allow-Origin"] == good
    # sin token: 401 legible por la app (lleva cabecera CORS) para mostrar "token incorrecto"
    r = s.get(base + "/api/status", headers={"Origin": good})
    assert r.status_code == 401 and r.headers["Access-Control-Allow-Origin"] == good


def test_cors_rejects_other_origins(cors_panel):
    s, base = cors_panel
    evil = "https://otra-web.github.io"
    assert s.options(base + "/api/status", headers={"Origin": evil}).status_code == 403
    r = s.get(base + "/api/status", headers={"Origin": evil, "Authorization": f"Bearer {TOKEN}"})
    assert "Access-Control-Allow-Origin" not in r.headers
    # la app y sus ficheros nunca llevan CORS
    assert s.options(base + "/index.html", headers={"Origin": "https://aitrace718.github.io"}).status_code == 403


def test_no_cors_by_default(panel):
    s, base, auth, *_ = panel
    r = s.get(base + "/api/status", headers={**auth, "Origin": "https://aitrace718.github.io"})
    assert "Access-Control-Allow-Origin" not in r.headers


def test_normalize_origin():
    from delta_bot.server import normalize_origin
    assert normalize_origin("https://AITrace718.github.io/") == "https://aitrace718.github.io"
    for bad in ("aitrace718.github.io", "https://aitrace718.github.io/delta-neutral-bot-/", "ftp://x"):
        with pytest.raises(ValueError):
            normalize_origin(bad)

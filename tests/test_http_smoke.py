"""Prueba de extremo a extremo: CLI real + cliente HTTP real contra un servidor local que imita /info."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from delta_bot.cli import main
from delta_bot.hl_api import ApiError, InfoClient

from .fakes import FakeClock, FakeInfo


@pytest.fixture
def server():
    fi = FakeInfo.default(FakeClock(time.time()))
    state = {"fail_next": 0}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if state["fail_next"] > 0:
                state["fail_next"] -= 1
                self.send_response(502)
                self.end_headers()
                return
            t = body["type"]
            if t == "metaAndAssetCtxs":
                out = fi.meta_and_ctxs()
            elif t == "spotMetaAndAssetCtxs":
                out = fi.spot_meta_and_ctxs()
            elif t == "l2Book":
                out = fi.l2_book(body["coin"])
            elif t == "fundingHistory":
                out = fi.funding_history(body["coin"], body["startTime"])
            else:
                self.send_response(422)
                self.end_headers()
                self.wfile.write(b"Failed to deserialize the JSON body")
                return
            data = json.dumps(out).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = HTTPServer(("127.0.0.1", 0), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield f"http://127.0.0.1:{srv.server_port}", state
    srv.shutdown()


def test_info_client_retries_and_errors(server):
    url, state = server
    c = InfoClient(url, backoff=0.01, session=None)
    c.session.trust_env = False            # sin proxies del sistema para localhost
    state["fail_next"] = 2                 # dos 502 seguidos: el tercer intento funciona
    meta, ctxs = c.meta_and_ctxs()
    assert meta["universe"][0]["name"] == "HYPE"
    with pytest.raises(ApiError, match="422"):
        c.post({"type": "noExiste"})       # error del cliente: sin reintentos


def test_cli_scan_and_run_once(server, tmp_path, monkeypatch, capsys):
    url, _ = server
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    (tmp_path / "config.yaml").write_text(f"mode: paper\napi_url: {url}\ncapital_usd: 1000\n")
    main(["scan"])
    assert "ENTRARÍA" in capsys.readouterr().out
    main(["run", "--once"])
    st = json.loads((tmp_path / "state.paper.json").read_text())
    assert "HYPE" in st["positions"] and st["positions"]["HYPE"]["status"] == "open"
    main(["status"])
    out = capsys.readouterr().out
    assert "HYPE [open]" in out
    main(["close-all"])
    st = json.loads((tmp_path / "state.paper.json").read_text())
    assert st["positions"] == {}
    assert (tmp_path / "bot.paper.log").exists()

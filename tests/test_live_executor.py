"""LiveExecutor contra un SDK falso con las mismas firmas que hyperliquid-python-sdk."""
import sys
import types

import pytest

from delta_bot.config import Config
from delta_bot.executors import ExchangeError, LiveExecutor
from delta_bot.markets import build_markets

from .fakes import FakeClock, FakeInfo


class FakeSdkExchange:
    calls = []

    # Firmas copiadas de hyperliquid/exchange.py
    def __init__(self, wallet, base_url=None, meta=None, vault_address=None, account_address=None,
                 spot_meta=None, perp_dexs=None, timeout=None):
        self.account_address = account_address

    def order(self, name, is_buy, sz, limit_px, order_type, reduce_only=False, cloid=None, builder=None):
        FakeSdkExchange.calls.append(("order", name, is_buy, sz, limit_px, order_type, reduce_only))
        return {"status": "ok", "response": {"type": "order", "data": {"statuses": [
            {"filled": {"totalSz": str(sz), "avgPx": str(limit_px), "oid": 1}}]}}}

    def usd_class_transfer(self, amount, to_perp):
        FakeSdkExchange.calls.append(("transfer", amount, to_perp))
        return {"status": "ok", "response": {"type": "default"}}

    def update_leverage(self, leverage, name, is_cross=True):
        FakeSdkExchange.calls.append(("leverage", leverage, name, is_cross))
        return {"status": "ok", "response": {"type": "default"}}


@pytest.fixture
def live(monkeypatch):
    eth = types.ModuleType("eth_account")

    class Account:
        @staticmethod
        def from_key(k):
            return types.SimpleNamespace(address="0xAPI")

    eth.Account = Account
    hl = types.ModuleType("hyperliquid")
    hl_ex = types.ModuleType("hyperliquid.exchange")
    hl_ex.Exchange = FakeSdkExchange
    monkeypatch.setitem(sys.modules, "eth_account", eth)
    monkeypatch.setitem(sys.modules, "hyperliquid", hl)
    monkeypatch.setitem(sys.modules, "hyperliquid.exchange", hl_ex)
    FakeSdkExchange.calls = []

    fi = FakeInfo.default(FakeClock())
    fi.clearinghouse_state = lambda user: {
        "assetPositions": [{"position": {
            "coin": "HYPE", "szi": "-10.0", "entryPx": "40.0", "liquidationPx": "57.1",
            "marginUsed": "200.0", "unrealizedPnl": "0.0", "leverage": {"type": "cross", "value": 2},
            "cumFunding": {"allTime": "0", "sinceChange": "0", "sinceOpen": "0"},
            "maxLeverage": 10, "positionValue": "400", "returnOnEquity": "0"}, "type": "oneWay"}],
        "marginSummary": {"accountValue": "350.0", "totalMarginUsed": "200.0",
                          "totalNtlPos": "400", "totalRawUsd": "750"},
        "crossMarginSummary": {"accountValue": "350.0", "totalMarginUsed": "200.0",
                               "totalNtlPos": "400", "totalRawUsd": "750"},
        "withdrawable": "150.0", "time": 0,
    }
    fi.spot_clearinghouse_state = lambda user: {"balances": [
        {"coin": "USDC", "token": 0, "hold": "0.0", "total": "12.5", "entryNtl": "0.0"},
        {"coin": "HYPE", "token": 150, "hold": "1.0", "total": "10.0", "entryNtl": "400"},
    ]}
    ex = LiveExecutor(Config(mode="live").validate(), fi, "0xkey", "0xMAIN", "https://x")
    ex.settle_seconds = 0
    ms = build_markets(fi.meta_and_ctxs(), fi.spot_meta_and_ctxs(), {"HYPE": "HYPE"})
    return ex, fi, ms


def test_account_parsing(live):
    ex, fi, ms = live
    a = ex.account()
    assert a.usdc_spot == 12.5
    assert a.spot == {"HYPE": 10.0} and a.spot_available("HYPE") == 9.0
    assert a.perp_value == 350 and a.perp_withdrawable == 150
    p = a.positions["HYPE"]
    assert p.szi == -10 and p.liq_px == 57.1 and p.entry_px == 40


def test_orders_use_ioc_and_right_names(live):
    ex, fi, ms = live
    m = ms["HYPE"]
    f = ex.spot_order(m, True, 1.5, 40.1)
    assert f.filled == 1.5
    ex.perp_order(m, True, 2, 40.2, reduce_only=True)
    ex.transfer_usdc(12.349, to_perp=True)
    ex.set_leverage("HYPE", 2)
    c = FakeSdkExchange.calls
    assert c[0] == ("order", "@107", True, 1.5, 40.1, {"limit": {"tif": "Ioc"}}, False)
    assert c[1] == ("order", "HYPE", True, 2, 40.2, {"limit": {"tif": "Ioc"}}, True)
    assert c[2] == ("transfer", 12.34, True)        # redondeo a céntimos hacia abajo
    assert c[3] == ("leverage", 2, "HYPE", True)


def test_unified_account_is_detected(live):
    ex, fi, ms = live
    orig = fi.clearinghouse_state
    fi.clearinghouse_state = lambda u: {**orig(u), "marginSummary": {"accountValue": "0.0"}}
    with pytest.raises(ExchangeError, match="modo estándar"):
        ex.account()

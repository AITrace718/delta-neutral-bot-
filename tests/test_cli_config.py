import time

import pytest

from delta_bot.cli import _mode_path, cmd_scan, cmd_status
from delta_bot.config import Config, ConfigError, load_config
from delta_bot.state import StateStore

from .fakes import FakeClock, FakeInfo


def test_defaults_are_valid():
    cfg = load_config(None)
    assert cfg.mode == "paper" and cfg.perp_leverage == 2


def test_unknown_keys_and_bad_values_are_rejected(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("capitl_usd: 100\n")
    with pytest.raises(ConfigError, match="desconocidas"):
        load_config(p)
    for bad in ({"perp_leverage": 10}, {"mode": "real"}, {"max_drawdown_pct": 5},
                {"exit_min_apr": 0.5}, {"coins": {"BTC": "UBTC", "ETH": "UBTC"}}):
        with pytest.raises(ConfigError):
            Config(**bad).validate()


def test_yaml_example_loads():
    from pathlib import Path
    cfg = load_config(Path(__file__).parent.parent / "config.example.yaml")
    assert cfg.mode == "paper"


def test_each_mode_has_its_own_state_file():
    assert _mode_path("state.json", "live") == "state.live.json"
    assert _mode_path("data/equity.csv", "paper") == "data/equity.paper.csv"


def test_scan_prints_table(capsys):
    fi = FakeInfo.default(FakeClock(time.time()))
    cmd_scan(Config().validate(), fi)
    out = capsys.readouterr().out
    assert "HYPE" in out and "ENTRARÍA" in out and "BTC" in out


def test_status_runs_in_paper(tmp_path, capsys):
    fi = FakeInfo.default(FakeClock(time.time()))
    cfg = Config(state_file=str(tmp_path / "s.json")).validate()
    cmd_status(cfg, fi, StateStore(cfg.state_file))
    assert "Capital actual" in capsys.readouterr().out

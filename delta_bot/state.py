"""Estado persistente del bot (sobrevive a reinicios)."""
from __future__ import annotations

import csv
import json
import os
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path


@dataclass
class BotState:
    version: int = 1
    # coin -> {"status": opening|open|closing, "opened_at": ts, "est_apr": x, "notional": usd}
    positions: dict = field(default_factory=dict)
    peak_equity: float = 0.0
    initial_equity: float | None = None
    started_at: float | None = None
    halted: bool = False
    halt_reason: str | None = None
    paper: dict | None = None


class StateStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(self) -> BotState:
        if not self.path.exists():
            return BotState()
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        known = {f.name for f in fields(BotState)}
        return BotState(**{k: v for k, v in raw.items() if k in known})

    def save(self, state: BotState) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(asdict(state), indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)   # escritura atómica: nunca queda un JSON a medias


class EquityLog:
    HEADER = ["time_utc", "equity", "peak", "positions", "est_apr"]

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def append(self, now: float, equity: float, peak: float, positions: str, est_apr: float) -> None:
        new = not self.path.exists()
        with self.path.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(self.HEADER)
            ts = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            w.writerow([ts, f"{equity:.4f}", f"{peak:.4f}", positions, f"{est_apr:.4f}"])

"""Avisos: siempre al log; avisos importantes también a Telegram si está configurado."""
from __future__ import annotations

import logging
import os
import time
from collections import deque

import requests

log = logging.getLogger("delta_bot")


class Notifier:
    def __init__(self, telegram_token: str | None = None, telegram_chat_id: str | None = None,
                 clock=time.time):
        self.token = telegram_token or os.environ.get("TELEGRAM_BOT_TOKEN")
        self.chat_id = telegram_chat_id or os.environ.get("TELEGRAM_CHAT_ID")
        self.clock = clock
        self.sent: deque[tuple[str, str]] = deque(maxlen=1000)   # útil en tests
        self.events: deque[dict] = deque(maxlen=300)              # lo que muestra el panel

    def _record(self, level: str, msg: str) -> None:
        self.sent.append((level, msg))
        self.events.append({"t": self.clock(), "level": level, "msg": msg})

    def _telegram(self, text: str) -> None:
        if not (self.token and self.chat_id):
            return
        try:
            requests.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={"chat_id": self.chat_id, "text": text[:4000]},
                timeout=10,
            )
        except Exception as e:   # un fallo de Telegram nunca debe parar el bot
            log.warning("No se pudo enviar a Telegram: %s", e)

    def info(self, msg: str) -> None:
        log.info(msg)
        self._record("info", msg)

    def event(self, msg: str) -> None:
        """Algo que conviene saber (apertura, cierre)."""
        log.info(msg)
        self._record("event", msg)
        self._telegram(f"ℹ️ {msg}")

    def warn(self, msg: str) -> None:
        log.warning(msg)
        self._record("warn", msg)
        self._telegram(f"⚠️ {msg}")

    def critical(self, msg: str) -> None:
        log.critical(msg)
        self._record("critical", msg)
        self._telegram(f"🚨 {msg}")

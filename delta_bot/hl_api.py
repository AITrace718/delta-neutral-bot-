"""Cliente de lectura (endpoint público /info de Hyperliquid) con reintentos."""
from __future__ import annotations

import time
from typing import Any

import requests


class ApiError(RuntimeError):
    pass


class InfoClient:
    def __init__(self, base_url: str, timeout: float = 10.0, retries: int = 3,
                 backoff: float = 1.0, session: requests.Session | None = None):
        self.url = base_url.rstrip("/") + "/info"
        self.timeout = timeout
        self.retries = retries
        self.backoff = backoff
        self.session = session or requests.Session()

    def post(self, body: dict) -> Any:
        last: Exception | None = None
        for attempt in range(self.retries):
            try:
                r = self.session.post(self.url, json=body, timeout=self.timeout)
            except (requests.ConnectionError, requests.Timeout) as e:
                last = e
            else:
                if r.status_code == 429 or r.status_code >= 500:
                    last = ApiError(f"HTTP {r.status_code} en {body.get('type')}")
                elif r.status_code >= 400:
                    # error del cliente: reintentar no lo arregla
                    raise ApiError(f"HTTP {r.status_code} en {body.get('type')}: {r.text[:200]}")
                else:
                    try:
                        return r.json()
                    except ValueError as e:
                        last = e
            if attempt < self.retries - 1:
                time.sleep(self.backoff * (2 ** attempt))
        raise ApiError(f"Fallo tras {self.retries} intentos ({body.get('type')}): {last}")

    # --- mercado ---
    def meta_and_ctxs(self) -> list:
        return self.post({"type": "metaAndAssetCtxs"})

    def spot_meta_and_ctxs(self) -> list:
        return self.post({"type": "spotMetaAndAssetCtxs"})

    def l2_book(self, coin: str) -> dict:
        return self.post({"type": "l2Book", "coin": coin})

    def funding_history(self, coin: str, start_ms: int, end_ms: int | None = None) -> list:
        body: dict[str, Any] = {"type": "fundingHistory", "coin": coin, "startTime": int(start_ms)}
        if end_ms is not None:
            body["endTime"] = int(end_ms)
        return self.post(body)

    # --- cuenta ---
    def clearinghouse_state(self, user: str) -> dict:
        return self.post({"type": "clearinghouseState", "user": user})

    def spot_clearinghouse_state(self, user: str) -> dict:
        return self.post({"type": "spotClearinghouseState", "user": user})

    def user_funding(self, user: str, start_ms: int) -> list:
        return self.post({"type": "userFunding", "user": user, "startTime": int(start_ms)})

"""
BrowserClient — single reusable interface to the Railway Browser Worker.

Environment:
    BROWSER_URL     — base URL of the deployed worker (required)
    BROWSER_API_KEY — API key for worker auth (required)
    BROWSER_CACHE_TTL — cache TTL in seconds (default 300)

Every public method talks only to the worker. No skill should call httpx/requests
directly against the worker.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Dict, Optional

import httpx

logger = logging.getLogger("browser-client")

_CACHE_TTL = int(os.getenv("BROWSER_CACHE_TTL", "300"))


class BrowserClient:
    def __init__(self) -> None:
        self.base_url = os.getenv("BROWSER_URL", "").rstrip("/")
        self.api_key = os.getenv("BROWSER_API_KEY", "")
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._session_id_counter = 0
        self._configured = bool(self.base_url and self.api_key)

    # ------------------------------------------------------------------ Cache
    def _cache_key(self, method: str, **kwargs: Any) -> str:
        parts = [method]
        for k in sorted(kwargs.keys()):
            if k in ("session_id", "selector", "full_page", "value"):
                continue
            parts.append(f"{k}={kwargs[k]}")
        return "|".join(parts)

    def _get_cache(self, key: str) -> Optional[Dict[str, Any]]:
        entry = self._cache.get(key)
        if not entry:
            return None
        if time.time() - entry["ts"] > _CACHE_TTL:
            self._cache.pop(key, None)
            return None
        return entry["data"]

    def _set_cache(self, key: str, data: Dict[str, Any]) -> None:
        self._cache[key] = {"ts": time.time(), "data": data}

    # ------------------------------------------------------------------ Helpers
    def _headers(self) -> Dict[str, str]:
        return {
            "X-API-Key": self.api_key,
            "Content-Type": "application/json",
        }

    def _request(
        self,
        method: str,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        retries: int = 2,
    ) -> Dict[str, Any]:
        if not self._configured:
            return {
                "success": False,
                "error": "BrowserClient not configured: set BROWSER_URL and BROWSER_API_KEY environment variables",
                "status_code": 503,
            }
        url = f"{self.base_url}{endpoint}"
        headers = self._headers()

        last_err: Optional[Exception] = None
        t0 = time.time()
        for attempt in range(1, retries + 1):
            try:
                with httpx.Client(
                    timeout=httpx.Timeout(
                        connect=10.0, read=30.0, write=30.0, pool=5.0
                    )
                ) as client:
                    resp = client.request(
                        method=method,
                        url=url,
                        params=params,
                        headers=headers,
                        json=json_body,
                    )
                    elapsed = time.time() - t0
                    logger.info(
                        "browser %s %s status=%d attempt=%d time=%.2fs",
                        method,
                        endpoint,
                        resp.status_code,
                        attempt,
                        elapsed,
                    )
                    if resp.status_code == 200:
                        return resp.json()
                    return {
                        "success": False,
                        "error": resp.text,
                        "status_code": resp.status_code,
                    }
            except (httpx.ConnectError, httpx.TimeoutException, httpx.ReadError) as exc:
                last_err = exc
                logger.warning(
                    "browser %s %s retry=%d/%d error=%s",
                    method,
                    endpoint,
                    attempt,
                    retries,
                    exc,
                )
                time.sleep(min(2 ** attempt, 5))
            except (json.JSONDecodeError, ValueError) as exc:
                last_err = exc
                logger.exception("browser %s %s invalid json", method, endpoint)
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                logger.exception("browser %s %s unexpected error", method, endpoint)
                break

        return {
            "success": False,
            "error": str(last_err) if last_err else "unknown error",
            "status_code": 504,
        }

    def _post(self, endpoint: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", endpoint, json_body=payload)

    # ------------------------------------------------------------------ Public API
    def health(self) -> Dict[str, Any]:
        return self._request("GET", "/health")

    def search(self, query: str, session_id: Optional[str] = None) -> Dict[str, Any]:
        if not session_id:
            session_id = self._new_session()
        cache_key = self._cache_key("search", query=query)
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached
        data = self._post("/search", {"query": query, "session_id": session_id, "engine": "duckduckgo"})
        if data.get("ok"):
            self._set_cache(cache_key, data)
        return data

    def browse(self, url: str, session_id: Optional[str] = None) -> Dict[str, Any]:
        if not session_id:
            session_id = self._new_session()
        return self._post("/browse", {"url": url, "session_id": session_id})

    def markdown(
        self,
        url: str,
        selector: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not session_id:
            session_id = self._new_session()
        cache_key = self._cache_key("markdown", url=url, selector=selector or "")
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached
        data = self._post("/markdown", {"url": url, "session_id": session_id, "selector": selector})
        if data.get("ok"):
            self._set_cache(cache_key, data)
        return data

    def extract(
        self,
        url: str,
        selector: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not session_id:
            session_id = self._new_session()
        cache_key = self._cache_key("extract", url=url, selector=selector or "")
        cached = self._get_cache(cache_key)
        if cached is not None:
            return cached
        data = self._post("/extract", {"url": url, "session_id": session_id, "selector": selector})
        if data.get("ok"):
            self._set_cache(cache_key, data)
        return data

    def screenshot(
        self,
        url: Optional[str] = None,
        selector: Optional[str] = None,
        full_page: bool = True,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not session_id:
            session_id = self._new_session()
        return self._post(
            "/screenshot",
            {
                "url": url,
                "session_id": session_id,
                "selector": selector,
                "full_page": full_page,
            },
        )

    def click(self, selector: str, session_id: str) -> Dict[str, Any]:
        return self._post("/click", {"selector": selector, "session_id": session_id})

    def fill(self, selector: str, value: str, session_id: str) -> Dict[str, Any]:
        return self._post("/fill", {"selector": selector, "value": value, "session_id": session_id})

    def close(self, session_id: str) -> Dict[str, Any]:
        return self._post("/close", {"session_id": session_id})

    # ------------------------------------------------------------------ Internals
    def _new_session(self) -> str:
        self._session_id_counter += 1
        return f"hermes-{int(time.time())}-{self._session_id_counter}"

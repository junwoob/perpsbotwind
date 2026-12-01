"""MyFundedPerps REST client and account WebSocket stream.

Schemas follow https://docs.myfundedperpetuals.com/openapi.yaml (checked 2026-11-29).

Key safety: the API key is read from its file at runtime, kept only in memory, and never
logged. A logging filter (install_redaction) also scrubs anything that looks like a bearer
token or an fp_ key from every log line, as a second line of defence.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote

from .ratelimit import RateLimiter

log = logging.getLogger("mfp.api")

LIVE_REST = "https://developers.myfundedperpetuals.com"
SANDBOX_REST = "https://sandbox.myfundedperpetuals.com"
LIVE_ACCOUNT_WS = "wss://account-stream.myfundedperpetuals.com/v1/stream"
SANDBOX_ACCOUNT_WS = "wss://account-stream.myfundedperpetuals.com/v1/sandbox/stream"

_SECRET_RE = re.compile(r"(Bearer\s+)\S+|fp_(?:test|live)_[A-Za-z0-9_\-]+|mfp_partner_\S+"
                        r"|https?://(?:\w+\.)?discord(?:app)?\.com/api/webhooks/\S+", re.I)


def redact(text: str) -> str:
    return _SECRET_RE.sub(lambda m: (m.group(1) or "") + "<redacted>", text)


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        clean = redact(msg)
        if clean != msg:
            record.msg, record.args = clean, ()
        if record.exc_info:  # tracebacks are formatted after filters: scrub them here too
            try:
                tb = logging.Formatter().formatException(record.exc_info)
            except Exception:
                tb = ""
            safe = redact(tb)
            if safe != tb:
                record.msg, record.args = f"{record.msg}\n{safe}", ()
                record.exc_info, record.exc_text = None, None
        return True


def install_redaction(logger: logging.Logger) -> None:
    for h in logger.handlers:
        h.addFilter(RedactFilter())
    logger.addFilter(RedactFilter())


def read_key(path: Path) -> Optional[str]:
    """Return the key text, or None if the file is missing/empty. Never logs the content."""
    try:
        text = Path(path).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as e:
        log.error("cannot read key file %s (%s)", path, type(e).__name__)
        return None
    return text or None


class ApiError(Exception):
    def __init__(self, status: int, code: str = "", message: str = "", request_id: str = "",
                 details: Any = None, body: Optional[dict] = None, retry_after: Optional[float] = None):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.request_id = request_id
        self.details = details
        self.body = body or {}
        self.retry_after = retry_after


class AuthError(ApiError):
    """401/403: wrong/revoked key, wrong host, or sandbox access lapsed. Never retried."""


class NetworkError(Exception):
    """The request may or may not have reached the server (timeout, reset)."""


def new_idem_key() -> str:
    return str(uuid.uuid4())


class MfpApi:
    def __init__(self, base_url: str, key: Optional[str], order_limiter: RateLimiter,
                 get_limiter: RateLimiter, session: Any = None, timeout: float = 10.0,
                 max_retries: int = 4, sleep: Callable[[float], None] = time.sleep):
        self.base_url = base_url.rstrip("/")
        self._key = key
        self.order_limiter = order_limiter
        self.get_limiter = get_limiter
        if session is None:
            import requests
            session = requests.Session()
        self.session = session
        self.timeout = timeout
        self.max_retries = max_retries
        self.sleep = sleep

    # ---------------------------------------------------------------- core
    def _headers(self, auth: bool, idem_key: Optional[str]) -> Dict[str, str]:
        h = {"Accept": "application/json", "User-Agent": "mfp-bot/1.0"}
        if auth:
            if not self._key:
                raise AuthError(401, "no_key", "no API key loaded")
            h["Authorization"] = "Bearer " + self._key
        if idem_key:
            h["Idempotency-Key"] = idem_key
        return h

    def request(self, method: str, path: str, *, params: Optional[dict] = None, body: Optional[dict] = None,
                idem_key: Optional[str] = None, auth: bool = True, kind: str = "get",
                ok_statuses=(200, 201, 202)) -> tuple:
        """Send one logical request, retrying transient failures.

        kind "get" uses the GET budget, "order" the order budget. A create/close retry reuses the
        same Idempotency-Key, so the server returns the original order (200) instead of a duplicate.
        Returns (status, json_body, headers).
        """
        url = self.base_url + path
        limiter = self.order_limiter if kind == "order" else self.get_limiter
        attempt = 0
        while True:
            attempt += 1
            limiter.acquire()
            try:
                resp = self.session.request(method, url, params=params, json=body,
                                            headers=self._headers(auth, idem_key), timeout=self.timeout)
            except Exception as e:  # requests.Timeout, ConnectionError, ...
                if attempt > self.max_retries:
                    raise NetworkError(f"{method} {path}: {type(e).__name__}") from None
                wait = min(30.0, 0.5 * 2 ** attempt) + random.uniform(0, 0.25)
                log.warning("network error on %s %s (%s), retry %d in %.1fs%s", method, path,
                            type(e).__name__, attempt, wait, " with same Idempotency-Key" if idem_key else "")
                self.sleep(wait)
                continue
            status = int(resp.status_code)
            try:
                data = resp.json() if getattr(resp, "content", b"x") else {}
            except Exception:
                data = {}
            headers = dict(getattr(resp, "headers", {}) or {})
            if headers.get("X-RateLimit-Warning") or headers.get("x-ratelimit-warning"):
                log.warning("server rate-limit warning on %s %s", method, path)
            if status in ok_statuses:
                return status, data, headers
            err = (data or {}).get("error") or {}
            retry_after = _retry_after(headers)
            if status in (401, 403):
                raise AuthError(status, err.get("code", ""), err.get("message", ""), err.get("request_id", ""),
                                err.get("details"), data)
            if status in (429, 500, 502, 503, 504) and attempt <= self.max_retries:
                wait = retry_after if retry_after is not None else min(30.0, 0.5 * 2 ** attempt)
                wait += random.uniform(0, 0.25)
                if status == 429:
                    limiter.penalize(wait)
                log.warning("HTTP %d on %s %s (%s), retry %d in %.1fs (request_id %s)", status, method, path,
                            err.get("code", ""), attempt, wait, err.get("request_id", ""))
                self.sleep(wait)
                continue
            raise ApiError(status, err.get("code", ""), err.get("message", ""), err.get("request_id", ""),
                           err.get("details"), data, retry_after)

    # ---------------------------------------------------------------- endpoints
    def list_markets(self) -> List[dict]:
        _, d, _ = self.request("GET", "/v1/markets", auth=False)
        return d.get("data", [])

    def list_accounts(self) -> List[dict]:
        _, d, _ = self.request("GET", "/v1/accounts")
        return d.get("data", [])

    def get_account(self, account_id: str) -> dict:
        _, d, _ = self.request("GET", f"/v1/accounts/{quote(account_id, safe='')}")
        return d.get("data", {})

    def get_trading_policy(self, account_id: str) -> dict:
        _, d, _ = self.request("GET", f"/v1/accounts/{quote(account_id, safe='')}/trading-policy")
        return d.get("data", {})

    def get_quote(self, market_id: str, side: str, size: float) -> dict:
        _, d, _ = self.request("GET", f"/v1/markets/{quote(market_id, safe='')}/quote",
                               params={"side": side, "size": _num(size)})
        return d.get("data", {})

    def list_positions(self, account_id: str, status: str = "open") -> List[dict]:
        _, d, _ = self.request("GET", "/v1/positions", params={"account_id": account_id, "status": status})
        return d.get("data", [])

    def get_position(self, position_id: str) -> dict:
        _, d, _ = self.request("GET", f"/v1/positions/{quote(position_id, safe='')}")
        return d.get("data", {})

    def list_working_orders(self, account_id: str) -> List[dict]:
        _, d, _ = self.request("GET", "/v1/orders", params={"account_id": account_id, "status": "working"})
        return d.get("data", [])

    def find_order_by_client_id(self, client_order_id: str, account_id: Optional[str] = None) -> Optional[dict]:
        p = {"client_order_id": client_order_id}
        if account_id:
            p["account_id"] = account_id
        _, d, _ = self.request("GET", "/v1/orders", params=p)
        rows = d.get("data", [])
        return rows[0] if rows else None

    def get_order(self, order_id: str) -> dict:
        _, d, _ = self.request("GET", f"/v1/orders/{quote(order_id, safe='')}")
        return d.get("data", {})

    def create_order(self, body: dict, idem_key: str) -> tuple:
        """POST /v1/orders. Returns (status, order). 201 new, 200 idempotent replay. 422 raises ApiError."""
        status, d, _ = self.request("POST", "/v1/orders", body=body, idem_key=idem_key, kind="order",
                                    ok_statuses=(200, 201))
        return status, d.get("data", {})

    def close_position(self, position_id: str, idem_key: str, client_order_id: Optional[str] = None) -> dict:
        body = {"type": "market"}
        if client_order_id:
            body["client_order_id"] = client_order_id
        _, d, _ = self.request("POST", f"/v1/positions/{quote(position_id, safe='')}/close", body=body,
                               idem_key=idem_key, kind="order", ok_statuses=(200, 201))
        return d.get("data", {})

    def cancel_order(self, order_id: str) -> dict:
        _, d, _ = self.request("DELETE", f"/v1/orders/{quote(order_id, safe='')}", kind="order")
        return d.get("data", {})

    def put_exit_orders(self, position_id: str, body: dict) -> dict:
        _, d, _ = self.request("PUT", f"/v1/positions/{quote(position_id, safe='')}/exit-orders", body=body,
                               kind="order")
        return d.get("data", {})

    def _bulk(self, path: str, idem_key: str, max_rounds: int = 60) -> dict:
        """cancel-all / close-all: repeat with the same key while the server answers 202 (running)."""
        for _ in range(max_rounds):
            status, d, h = self.request("POST", path, body={}, idem_key=idem_key, kind="order")
            op = d.get("data", {})
            if status != 202 and op.get("status", "completed") == "completed":
                return op
            wait = _retry_after(h)
            self.sleep(1.0 if wait is None else wait)
        raise ApiError(0, "bulk_incomplete", f"{path} still running after {max_rounds} rounds")

    def cancel_all_orders(self, account_id: str, idem_key: str) -> dict:
        return self._bulk(f"/v1/accounts/{quote(account_id, safe='')}/cancel-all-orders", idem_key)

    def close_all_positions(self, account_id: str, idem_key: str) -> dict:
        return self._bulk(f"/v1/accounts/{quote(account_id, safe='')}/close-all-positions", idem_key)


def _retry_after(headers: dict) -> Optional[float]:
    for k, v in (headers or {}).items():
        if k.lower() == "retry-after":
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
    return None


def _num(x: float) -> str:
    return format(x, ".10f").rstrip("0").rstrip(".")


# ======================================================================== account WebSocket
class AccountStream:
    """Account WebSocket (docs: account-streaming.md).

    Pushes every frame (snapshot / order / fill / position / account events) to `on_frame`.
    Resumes with resume/last_seq/since after a drop; treats 45 s of silence as dead;
    stops for good on 401/403 at upgrade or close code 4001 (key revoked / sandbox lapsed).
    """

    FATAL_CLOSE = {4001}

    def __init__(self, url: str, key: str, on_frame: Callable[[dict], None],
                 on_status: Callable[[str, str], None] = lambda s, d: None, silence_sec: float = 45.0):
        self.url = url
        self._key = key
        self.on_frame = on_frame
        self.on_status = on_status
        self.silence_sec = silence_sec
        self.stream_id: Optional[str] = None
        self.last_seq: Optional[int] = None
        self.last_time: Optional[int] = None
        self.stopped = False
        self.fatal = False

    def _connect_url(self) -> str:
        if self.stream_id and self.last_seq is not None and self.last_time is not None:
            return f"{self.url}?resume={quote(self.stream_id)}&last_seq={self.last_seq}&since={self.last_time}"
        return self.url

    async def run(self) -> None:
        import websockets
        backoff = 1.0
        while not self.stopped:
            try:
                async with websockets.connect(self._connect_url(), max_size=2 ** 24,
                                              additional_headers={"Authorization": "Bearer " + self._key},
                                              ping_interval=20, ping_timeout=20) as ws:
                    backoff = 1.0
                    self.on_status("connected", "")
                    while not self.stopped:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=self.silence_sec)
                        except asyncio.TimeoutError:
                            log.warning("account stream silent for %.0fs, reconnecting", self.silence_sec)
                            break
                        frame = json.loads(raw)
                        t = frame.get("type")
                        if t == "hello":
                            if not frame.get("resumed"):
                                self.stream_id = frame.get("stream_id")
                            log.info("account stream hello resumed=%s env=%s", frame.get("resumed"),
                                     frame.get("environment"))
                        if frame.get("seq") is not None:
                            self.last_seq = int(frame["seq"])
                        if frame.get("time") is not None:
                            self.last_time = int(frame["time"])
                        if t == "error":
                            log.error("account stream error frame: %s %s", frame.get("code"), frame.get("message"))
                        if t == "reconnect":
                            break
                        self.on_frame(frame)
            except Exception as e:  # noqa: BLE001
                code = _ws_fail_code(e)
                if code in (401, 403) or code in self.FATAL_CLOSE:
                    self.fatal = True
                    self.stopped = True
                    log.error("account stream refused (%s). Key revoked/wrong environment/sandbox lapsed. "
                              "Not retrying.", code)
                    self.on_status("fatal", str(code))
                    return
                log.warning("account stream dropped (%s: %s)", type(e).__name__, code or "")
            self.on_status("down", "")
            if self.stopped:
                return
            wait = min(60.0, backoff) + random.uniform(0, 1.0)
            backoff = min(60.0, backoff * 2)
            await asyncio.sleep(wait)


def _ws_fail_code(e: Exception) -> Optional[int]:
    """HTTP status of a refused upgrade, or the close code of a closed socket."""
    resp = getattr(e, "response", None)
    if resp is not None and getattr(resp, "status_code", None):
        return int(resp.status_code)
    sc = getattr(e, "status_code", None)
    if sc:
        return int(sc)
    for attr in ("rcvd", "sent"):
        frame = getattr(e, attr, None)
        if frame is not None and getattr(frame, "code", None):
            return int(frame.code)
    code = getattr(e, "code", None)
    return int(code) if isinstance(code, int) else None

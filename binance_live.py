"""Signed Binance USD-M Futures execution client (standard library only).

Strict safety boundaries:
- Only allowlisted USD-M Futures endpoints are callable; withdrawal, transfer,
  and spot endpoints are permanently forbidden.
- Credentials are read only from a restricted regular JSON file (never symlinks,
  never world-readable, never command-line arguments, never logged).
- Decimal precision formatting enforces exchange stepSize/tickSize without
  scientific notation.
"""

from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP, ROUND_UP
import hashlib
import hmac
import json
import os
import stat
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BASE_URL = "https://fapi.binance.com"

# Strictly allowlisted USD-M Futures endpoints only (NO withdraw/transfer/spot).
ALLOWLIST = {
    ("GET", "/fapi/v1/time"),
    ("GET", "/fapi/v2/account"),
    ("GET", "/fapi/v2/positionRisk"),
    ("GET", "/fapi/v1/positionSide/dual"),
    ("GET", "/fapi/v1/openOrders"),
    ("GET", "/fapi/v1/openAlgoOrders"),
    ("GET", "/fapi/v1/userTrades"),
    ("POST", "/fapi/v1/marginType"),
    ("POST", "/fapi/v1/leverage"),
    ("POST", "/fapi/v1/order"),
    ("POST", "/fapi/v1/algoOrder"),
    ("DELETE", "/fapi/v1/order"),
    ("DELETE", "/fapi/v1/algoOrder"),
    ("DELETE", "/fapi/v1/allOpenOrders"),
}


class BinanceAPIError(RuntimeError):
    def __init__(self, status, code, msg):
        super().__init__(f"Binance HTTP {status} code={code}: {msg}")
        self.status = status
        self.code = code
        self.msg = msg


def format_step(value, step, rounding=ROUND_DOWN):
    """Format a positive float to an exact exchange stepSize/tickSize string."""
    d_val = Decimal(str(value))
    d_step = Decimal(str(step)).normalize()
    if d_step <= 0:
        raise ValueError("Invalid exchange step")
    units = (d_val / d_step).to_integral_value(rounding=rounding)
    quantized = (units * d_step).quantize(d_step)
    if quantized <= 0:
        raise ValueError("Rounded exchange amount is non-positive")
    text = format(quantized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def format_stop_price(value, side, tick):
    """LONG protective stop rounds down; SHORT protective stop rounds up."""
    return format_step(value, tick, ROUND_DOWN if side == "LONG" else ROUND_UP)


def load_credentials(path):
    """Load Binance API key/secret from a private regular JSON file."""
    target = Path(path)
    if target.is_symlink() or not target.exists() or not target.is_file():
        raise ValueError("Live credential file must exist and be a regular non-symlink file")
    mode = stat.S_IMODE(target.stat().st_mode)
    if mode & 0o007:
        raise ValueError("Live credential file must not be world-readable (use chmod 0640 or 0600)")
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Invalid credential JSON structure")
    key = str(data.get("api_key") or "").strip()
    secret = str(data.get("api_secret") or "").strip()
    if not key or not secret:
        raise ValueError("Binance api_key and api_secret must both be non-empty")
    return key, secret


class BinanceLiveClient:
    """Minimal signed USD-M Futures client with server-clock sync and safety allowlist."""

    def __init__(self, api_key, api_secret, base_url=BASE_URL, clock=None, transport=None):
        self._key = api_key
        self._secret = api_secret.encode("utf-8")
        self.base_url = base_url.rstrip("/")
        self.clock = clock or (lambda: time.time_ns() // 1_000_000)
        self._transport = transport or self._http_send
        self.time_offset_ms = 0

    def _http_send(self, method, url, headers):
        req = Request(url, headers=headers, method=method)
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, resp.read(4 * 1024 * 1024 + 1)
        except HTTPError as exc:
            body = exc.read(65536)
            status = exc.code
            exc.close()
            return status, body
        except (URLError, TimeoutError, OSError) as exc:
            raise BinanceAPIError(503, -1, str(exc)) from exc

    def request(self, method, path, params=None, signed=True):
        method = method.upper()
        if (method, path) not in ALLOWLIST:
            raise ValueError(f"Forbidden Binance endpoint: {method} {path}")
        query = dict(params or {})
        headers = {"User-Agent": "BIAN-V91-Live/1.0"}
        if signed:
            query["timestamp"] = int(self.clock() + self.time_offset_ms)
            query.setdefault("recvWindow", 5000)
            qs = urlencode(query)
            sig = hmac.new(self._secret, qs.encode("utf-8"), hashlib.sha256).hexdigest()
            qs = qs + "&signature=" + sig
            headers["X-MBX-APIKEY"] = self._key
        else:
            qs = urlencode(query)
        url = self.base_url + path + (("?" + qs) if qs else "")
        status, raw = self._transport(method, url, headers)
        if len(raw) > 4 * 1024 * 1024:
            raise BinanceAPIError(status, -1, "Oversized response")
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception as exc:
            raise BinanceAPIError(status, -1, f"Non-JSON response: {exc}") from exc
        if status >= 400 or (isinstance(payload, dict) and "code" in payload and int(payload["code"]) < 0):
            code = payload.get("code", -1) if isinstance(payload, dict) else -1
            msg = payload.get("msg", "HTTP error") if isinstance(payload, dict) else str(payload)
            raise BinanceAPIError(status, int(code), str(msg))
        return payload

    def sync_time(self):
        local_before = self.clock()
        data = self.request("GET", "/fapi/v1/time", signed=False)
        server_time = int(data["serverTime"])
        local_after = self.clock()
        self.time_offset_ms = server_time - ((local_before + local_after) // 2)
        return server_time

    def get_position_mode(self):
        data = self.request("GET", "/fapi/v1/positionSide/dual")
        return bool(data.get("dualSidePosition"))

    def get_account(self):
        return self.request("GET", "/fapi/v2/account")

    def get_positions(self):
        rows = self.request("GET", "/fapi/v2/positionRisk")
        return {
            r["symbol"]: r
            for r in rows
            if abs(float(r.get("positionAmt") or 0)) > 0
        }

    def get_open_orders(self, symbol=None):
        params = dict(symbol=symbol) if symbol else {}
        return self.request("GET", "/fapi/v1/openOrders", params=params)

    def get_open_algo_orders(self, symbol=None):
        params = dict(symbol=symbol) if symbol else {}
        try:
            data = self.request("GET", "/fapi/v1/openAlgoOrders", params=params)
            if isinstance(data, dict) and isinstance(data.get("orders"), list):
                return data["orders"]
            return data if isinstance(data, list) else []
        except BinanceAPIError as exc:
            # Older endpoints / accounts without algo orders may return 404 or unsupported.
            if exc.status in (400, 404):
                return []
            raise

    def get_user_trades(self, symbol, start_time=None, limit=50):
        params = dict(symbol=symbol, limit=limit)
        if start_time is not None:
            params["startTime"] = int(start_time)
        return self.request("GET", "/fapi/v1/userTrades", params=params)

    def ensure_isolated_and_leverage(self, symbol, leverage):
        try:
            self.request("POST", "/fapi/v1/marginType", params=dict(symbol=symbol, marginType="ISOLATED"))
        except BinanceAPIError as exc:
            # -4046: No need to change margin type (already ISOLATED).
            if exc.code != -4046:
                raise
        return self.request("POST", "/fapi/v1/leverage", params=dict(symbol=symbol, leverage=int(leverage)))

    def place_market_order(self, symbol, order_side, qty, step, reduce_only=False, client_order_id=None):
        params = dict(
            symbol=symbol,
            side=order_side,
            type="MARKET",
            quantity=format_step(qty, step, ROUND_DOWN),
            newOrderRespType="RESULT",
        )
        if reduce_only:
            params["reduceOnly"] = "true"
        if client_order_id:
            params["newClientOrderId"] = client_order_id
        return self.request("POST", "/fapi/v1/order", params=params)

    def place_stop_market(self, symbol, position_side, stop_price, tick, client_order_id=None):
        """Place exchange-side MARK_PRICE STOP_MARKET closePosition=true order.

        Falls back to /fapi/v1/algoOrder if Binance returns -4120 (conditional orders
        migrated to Algo Order API).
        """
        close_side = "SELL" if position_side == "LONG" else "BUY"
        price_str = format_stop_price(stop_price, position_side, tick)
        params = dict(
            symbol=symbol,
            side=close_side,
            type="STOP_MARKET",
            stopPrice=price_str,
            closePosition="true",
            workingType="MARK_PRICE",
            priceProtect="TRUE",
        )
        if client_order_id:
            params["newClientOrderId"] = client_order_id
        try:
            resp = self.request("POST", "/fapi/v1/order", params=params)
            return dict(kind="ORDER", orderId=str(resp["orderId"]), stopPrice=float(price_str), raw=resp)
        except BinanceAPIError as exc:
            if exc.code != -4120:
                raise
            algo_params = dict(
                algoType="CONDITIONAL",
                symbol=symbol,
                side=close_side,
                type="STOP_MARKET",
                triggerPrice=price_str,
                closePosition="true",
                workingType="MARK_PRICE",
                priceProtect="TRUE",
            )
            if client_order_id:
                algo_params["clientAlgoId"] = client_order_id
            resp = self.request("POST", "/fapi/v1/algoOrder", params=algo_params)
            aid = resp.get("algoId") or resp.get("orderId")
            return dict(kind="ALGO", orderId=str(aid), stopPrice=float(price_str), raw=resp)

    def cancel_stop(self, symbol, stop_ref):
        if not stop_ref or not stop_ref.get("orderId"):
            return None
        try:
            if stop_ref.get("kind") == "ALGO":
                return self.request("DELETE", "/fapi/v1/algoOrder", params=dict(symbol=symbol, algoId=stop_ref["orderId"]))
            return self.request("DELETE", "/fapi/v1/order", params=dict(symbol=symbol, orderId=stop_ref["orderId"]))
        except BinanceAPIError as exc:
            # -2011 Unknown order (already filled or cancelled).
            if exc.code in (-2011, -2013):
                return None
            raise

    def cancel_all_symbol_stops(self, symbol):
        """Cancel all open regular and conditional orders on a symbol (used after exit)."""
        try:
            self.request("DELETE", "/fapi/v1/allOpenOrders", params=dict(symbol=symbol))
        except BinanceAPIError:
            pass
        for ao in self.get_open_algo_orders(symbol):
            aid = ao.get("algoId")
            if aid is not None:
                self.cancel_stop(symbol, dict(kind="ALGO", orderId=str(aid)))

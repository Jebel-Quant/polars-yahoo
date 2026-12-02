"""HTTP access to Yahoo's chart endpoint.

A browser-impersonating ``curl_cffi`` session is used because Yahoo
rate-limits clients that don't look like a browser. Sessions live in a
module-level pool and outlast a single call, so their connections are reused.
A request takes a session out of the pool and puts it back afterwards, which
means a ``curl_cffi`` session is never used by two threads at once.
"""

from __future__ import annotations

import atexit
import numbers
import queue
import random
import time
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, Protocol
from urllib.parse import quote

from curl_cffi import requests as _requests

from .exceptions import NetworkError, RateLimitError, ResponseError, TickerNotFoundError

CHART_URL = "https://query2.finance.yahoo.com/v8/finance/chart/{ticker}"

# Request defaults, shared with Ticker and download so the three cannot drift apart.
TIMEOUT = 30.0
RETRIES = 3
BACKOFF = 1.0


def _is_number(value: object) -> bool:
    """Return True for a real number that is not a bool."""
    return isinstance(value, numbers.Real) and not isinstance(value, bool)


def check_request_settings(timeout: float, retries: int, backoff: float) -> None:
    """Check the request settings before any request is made.

    Raises TypeError unless ``timeout`` and ``backoff`` are numbers and ``retries`` an
    integer (``bool`` is rejected for all three), and ValueError unless ``timeout > 0``,
    ``retries >= 0`` and ``backoff >= 0``.
    """
    for name, value in (("timeout", timeout), ("backoff", backoff)):
        if not _is_number(value):
            raise TypeError(f"{name} must be a number, got {value!r}")  # noqa: TRY003 - argument validation; a TypeError with context is the idiom
    if not isinstance(retries, numbers.Integral) or isinstance(retries, bool):
        raise TypeError(f"retries must be an integer, got {retries!r}")  # noqa: TRY003 - argument validation; a TypeError with context is the idiom
    if not timeout > 0:
        raise ValueError(f"timeout must be positive, got {timeout!r}")  # noqa: TRY003 - argument validation; a ValueError with context is the idiom
    if retries < 0:
        raise ValueError(f"retries must not be negative, got {retries!r}")  # noqa: TRY003 - argument validation; a ValueError with context is the idiom
    if not backoff >= 0:
        raise ValueError(f"backoff must not be negative, got {backoff!r}")  # noqa: TRY003 - argument validation; a ValueError with context is the idiom


class Response(Protocol):
    """The subset of a response object this package relies on."""

    status_code: int

    def json(self) -> Any:
        """Decode the body as JSON."""
        ...


class Session(Protocol):
    """Anything with a ``requests``-style ``get`` — lets tests inject a fake."""

    def get(self, url: str, *, params: dict[str, Any], timeout: float) -> Response:
        """Issue a GET request."""
        ...


def _new_session() -> Session:
    """Create a browser-impersonating session."""
    return _requests.Session(impersonate="chrome")


# Idle sessions. It grows to at most the number of requests that ran at the same time.
_pool: queue.SimpleQueue[Session] = queue.SimpleQueue()


def _close_pool() -> None:
    """Close every idle pooled session; registered to run at interpreter exit."""
    while True:
        try:
            session = _pool.get_nowait()
        except queue.Empty:
            return
        close = getattr(session, "close", None)
        if callable(close):
            close()


atexit.register(_close_pool)


@contextmanager
def pooled_session() -> Generator[Session]:
    """Lend an idle session from the pool, or a new one if none is idle, and return it afterwards."""
    try:
        session = _pool.get_nowait()
    except queue.Empty:
        session = _new_session()
    try:
        yield session
    finally:
        _pool.put(session)


def _jitter(cap: float) -> float:
    """Return a random wait between 0 and ``cap`` seconds ("full jitter").

    Randomising the wait keeps concurrent requests that failed together from all
    retrying at the same moment. This is the one source of randomness, so tests can pin it.
    """
    # Not security-relevant: the randomness only spreads retries out in time.
    return random.uniform(0, cap)  # noqa: S311  # nosec B311


def _send(
    session: Session, url: str, params: dict[str, Any], ticker: str, timeout: float, retries: int, backoff: float
) -> Response:
    """Issue the GET, retrying HTTP 429, 5xx and transport failures with jittered exponential backoff.

    Before retry ``n`` (from 1) it waits a random time between 0 and ``backoff * 2**(n - 1)``
    seconds. Once the retries are spent, a 429 raises RateLimitError, a transport failure
    raises NetworkError, and a 5xx response is returned for ``_decode`` to report.
    """
    for attempt in range(retries + 1):
        if attempt:
            time.sleep(_jitter(backoff * 2 ** (attempt - 1)))
        last = attempt == retries
        try:
            response = session.get(url, params=params, timeout=timeout)
        except OSError as exc:  # curl_cffi's RequestException is an OSError
            if last:
                raise NetworkError(ticker, str(exc)) from exc
            continue
        if response.status_code != 429 and (response.status_code < 500 or last):
            return response
    raise RateLimitError(ticker, retries)


_MALFORMED = "malformed chart payload"


def _first_result(ticker: str, status: int, results: Any) -> dict[str, Any]:
    """Return the first chart ``result``, or raise ResponseError when it is not an object."""
    result = results[0] if isinstance(results, list) else None
    if not isinstance(result, dict):
        raise ResponseError(ticker, status, _MALFORMED)
    return result


def _decode(ticker: str, response: Response) -> dict[str, Any]:
    """Return the single chart ``result`` from ``response``, or raise the matching YahooError."""
    try:
        payload = response.json()
    except ValueError as exc:
        raise ResponseError(ticker, response.status_code, "body is not JSON") from exc

    chart = payload.get("chart") if isinstance(payload, dict) else None
    if not isinstance(chart, dict):
        raise ResponseError(ticker, response.status_code, _MALFORMED)
    error = chart.get("error")
    results = chart.get("result")
    if results and not error:
        return _first_result(ticker, response.status_code, results)
    reason = error.get("description") if isinstance(error, dict) else None
    if response.status_code in (200, 404):
        raise TickerNotFoundError(ticker, reason)
    raise ResponseError(ticker, response.status_code, reason or "unexpected response")


def get_chart(
    ticker: str,
    params: dict[str, Any],
    *,
    session: Session | None = None,
    timeout: float = TIMEOUT,
    retries: int = RETRIES,
    backoff: float = BACKOFF,
) -> dict[str, Any]:
    """Fetch ``/v8/finance/chart/{ticker}`` and return its single ``result`` object.

    Retries HTTP 429, 5xx and transport failures with exponential backoff: the wait
    before each retry is random, capped at ``backoff`` and doubling each time. Once the
    retries are spent, a 429 raises :class:`RateLimitError`, a 5xx :class:`ResponseError`,
    and a transport failure :class:`NetworkError`. Raises :class:`TickerNotFoundError`
    when Yahoo reports no data for the symbol.
    """
    # Escape every reserved character so the symbol stays one path segment.
    url = CHART_URL.format(ticker=quote(ticker, safe=""))
    if session is None:
        with pooled_session() as pooled:
            response = _send(pooled, url, params, ticker, timeout, retries, backoff)
    else:
        response = _send(session, url, params, ticker, timeout, retries, backoff)
    return _decode(ticker, response)

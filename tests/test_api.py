"""Tests for the HTTP layer and the public Ticker/download API, against a fake session."""

from __future__ import annotations

import datetime as dt
import queue
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from urllib.parse import unquote

import polars as pl
import pytest
from conftest import JAN2, JAN3, NOT_FOUND, FakeResponse, FakeSession, chart_payload

import polars_yahoo as yh
from polars_yahoo import _download, _http


def _quote_is_null() -> dict:
    """A chart payload whose ``indicators.quote`` entry is null."""
    payload = chart_payload([JAN2])
    payload["chart"]["result"][0]["indicators"]["quote"] = [None]
    return payload


def _short_columns() -> dict:
    """A chart payload with two timestamps but one-element price columns."""
    payload = chart_payload([JAN2, JAN3])
    quote = payload["chart"]["result"][0]["indicators"]["quote"][0]
    for name in ("open", "high", "low", "close", "volume"):
        quote[name] = quote[name][:1]
    return payload


class _ProbeSession:
    """Answers every request with one bar, and fails if two threads use it at once."""

    def __init__(self) -> None:
        """Start idle."""
        self.busy = threading.Lock()

    def get(self, url: str, *, params: dict, timeout: float) -> FakeResponse:
        """Hold the session briefly so overlapping use would be caught."""
        if not self.busy.acquire(blocking=False):
            raise AssertionError("session used by two threads at once")  # noqa: TRY003
        try:
            time.sleep(0.01)
            return FakeResponse(200, chart_payload([JAN2]))
        finally:
            self.busy.release()


class _SessionFactory:
    """Stands in for ``_http._new_session`` and counts the sessions it creates."""

    def __init__(self) -> None:
        """Nothing created yet."""
        self.created = 0
        self._lock = threading.Lock()

    def __call__(self) -> _ProbeSession:
        """Create and count a probe session."""
        with self._lock:
            self.created += 1
        return _ProbeSession()


@pytest.fixture
def session_factory(monkeypatch) -> _SessionFactory:
    """Give the default path an empty pool whose new sessions are counted probes."""
    factory = _SessionFactory()
    monkeypatch.setattr(_http, "_pool", queue.SimpleQueue())
    monkeypatch.setattr(_http, "_new_session", factory)
    return factory


@pytest.fixture
def backoff_sleeps(monkeypatch) -> list[float]:
    """Record the retry waits instead of sleeping, so retried failures don't slow the suite.

    The jitter is pinned to its cap, so each recorded wait is the cap for that retry
    and the backoff schedule can be asserted exactly.
    """
    sleeps: list[float] = []
    monkeypatch.setattr(_http.time, "sleep", sleeps.append)
    monkeypatch.setattr(_http, "_jitter", lambda cap: cap)
    return sleeps


MALFORMED_RESULTS = pytest.mark.parametrize(
    "payload", [_quote_is_null(), _short_columns()], ids=["null-quote", "short"]
)
ERROR_IS_A_STRING = FakeResponse(500, {"chart": {"result": None, "error": "boom"}})


class TestHttp:
    """Retry, error mapping and session handling in the HTTP layer."""

    def test_retries_429_then_succeeds(self, monkeypatch):
        """A transient 429 is retried and the later success returned."""
        monkeypatch.setattr(_http.time, "sleep", lambda s: None)
        session = FakeSession({"AAPL": [FakeResponse(429, {}), chart_payload([JAN2])]})
        assert _http.get_chart("AAPL", {}, session=session)["timestamp"] == [JAN2]
        assert len(session.calls) == 2

    def test_gives_up_after_retries(self, backoff_sleeps):
        """Persistent 429s raise RateLimitError after exponential backoff."""
        session = FakeSession({"AAPL": [FakeResponse(429, {})] * 3})
        with pytest.raises(yh.RateLimitError, match="after 2 retries") as info:
            _http.get_chart("AAPL", {}, session=session, retries=2, backoff=0.5)
        assert backoff_sleeps == [0.5, 1.0]
        assert info.value.retries == 2

    def test_retry_waits_are_jittered_within_their_cap(self, monkeypatch):
        """Each wait is random between 0 and its doubling cap, so concurrent retries spread out."""
        sleeps: list[float] = []
        monkeypatch.setattr(_http.time, "sleep", sleeps.append)
        session = FakeSession({"AAPL": [FakeResponse(429, {})] * 6})
        with pytest.raises(yh.RateLimitError):
            _http.get_chart("AAPL", {}, session=session, retries=5, backoff=0.5)
        caps = [0.5, 1.0, 2.0, 4.0, 8.0]
        assert len(sleeps) == len(caps)
        assert all(0 <= wait <= cap for wait, cap in zip(sleeps, caps, strict=True))
        assert sleeps != caps  # randomised, not the fixed schedule

    @pytest.mark.parametrize(
        "failure", [OSError("Connection reset"), FakeResponse(503, {})], ids=["transport", "http-503"]
    )
    def test_retries_transient_failure_then_succeeds(self, backoff_sleeps, failure):
        """A transport error or a 5xx is retried like a 429, and the later success returned."""
        session = FakeSession({"AAPL": [failure, chart_payload([JAN2])]})
        assert _http.get_chart("AAPL", {}, session=session)["timestamp"] == [JAN2]
        assert len(session.calls) == 2
        assert backoff_sleeps == [_http.BACKOFF]

    def test_gives_up_on_transport_errors_after_retries(self, backoff_sleeps):
        """Persistent transport errors raise NetworkError after ``retries + 1`` attempts."""
        session = FakeSession({"AAPL": OSError("Connection reset")})
        with pytest.raises(yh.NetworkError, match="Connection reset"):
            _http.get_chart("AAPL", {}, session=session, retries=2, backoff=0.5)
        assert len(session.calls) == 3
        assert backoff_sleeps == [0.5, 1.0]

    def test_does_not_retry_other_client_errors(self, backoff_sleeps):
        """A 4xx other than 429 is answered at once, with no retry."""
        session = FakeSession({"NOPE": FakeResponse(404, NOT_FOUND)})
        with pytest.raises(yh.TickerNotFoundError):
            _http.get_chart("NOPE", {}, session=session)
        assert len(session.calls) == 1
        assert backoff_sleeps == []

    def test_not_found(self):
        """Yahoo's not-found error maps to TickerNotFoundError naming the ticker."""
        session = FakeSession({"NOPE": FakeResponse(404, NOT_FOUND)})
        with pytest.raises(yh.TickerNotFoundError, match="delisted") as info:
            _http.get_chart("NOPE", {}, session=session)
        assert info.value.ticker == "NOPE"

    def test_non_json_body(self, backoff_sleeps):
        """A non-JSON body raises YahooError with the HTTP status."""
        session = FakeSession({"AAPL": FakeResponse(502, ValueError("not json"))})
        with pytest.raises(yh.YahooError, match="HTTP 502"):
            _http.get_chart("AAPL", {}, session=session)

    def test_server_error_with_json_error(self, backoff_sleeps):
        """A 5xx with a JSON error is a YahooError, not a not-found."""
        session = FakeSession(
            {"AAPL": FakeResponse(500, {"chart": {"result": None, "error": {"description": "boom"}}})}
        )
        with pytest.raises(yh.YahooError, match="boom") as info:
            _http.get_chart("AAPL", {}, session=session)
        assert not isinstance(info.value, yh.TickerNotFoundError)

    @pytest.mark.parametrize("body", [None, [1, 2], "text", {"chart": "oops"}, {}, {"unexpected": 1}])
    def test_non_object_body_is_a_response_error(self, body):
        """A JSON body that is not an object, or whose ``chart`` is missing or not an object, raises ResponseError."""
        session = FakeSession({"AAPL": FakeResponse(200, body)})
        with pytest.raises(yh.ResponseError, match="malformed chart payload") as info:
            _http.get_chart("AAPL", {}, session=session)
        assert info.value.status == 200

    @pytest.mark.parametrize("results", [["oops"], [None], "oops"])
    def test_non_object_result_is_a_response_error(self, results):
        """A ``result`` that is not a list of objects raises ResponseError."""
        session = FakeSession({"AAPL": FakeResponse(200, {"chart": {"result": results, "error": None}})})
        with pytest.raises(yh.ResponseError, match="malformed chart payload"):
            _http.get_chart("AAPL", {}, session=session)

    def test_error_that_is_not_an_object_is_a_response_error(self, backoff_sleeps):
        """A chart ``error`` that is a string, not an object, raises ResponseError, not AttributeError."""
        session = FakeSession({"AAPL": ERROR_IS_A_STRING})
        with pytest.raises(yh.ResponseError, match="HTTP 500: unexpected response"):
            _http.get_chart("AAPL", {}, session=session)

    def test_transport_error_is_a_network_error(self, backoff_sleeps):
        """A request that never gets a response raises NetworkError, chained to the cause."""
        cause = OSError("Connection timed out")
        session = FakeSession({"AAPL": cause})
        with pytest.raises(yh.NetworkError, match="Connection timed out") as info:
            _http.get_chart("AAPL", {}, session=session)
        assert isinstance(info.value, yh.YahooError)
        assert info.value.ticker == "AAPL"
        assert info.value.__cause__ is cause

    def test_pooled_session_is_returned_and_reused(self, session_factory):
        """A lent session goes back to the pool, so the next request reuses it."""
        with _http.pooled_session() as first:
            pass
        with _http.pooled_session() as second:
            assert second is first
        assert session_factory.created == 1

    def test_pool_lends_distinct_sessions_at_once(self, session_factory):
        """Sessions lent at the same time are never the same object."""
        with _http.pooled_session() as first, _http.pooled_session() as second:
            assert first is not second
        assert session_factory.created == 2

    def test_close_pool_closes_idle_sessions(self, monkeypatch):
        """At exit every idle pooled session is closed and the pool is emptied."""

        class Closable:
            """A pooled session stand-in that records whether it was closed."""

            closed = False

            def close(self) -> None:
                """Mark the session closed."""
                self.closed = True

        pool: queue.SimpleQueue = queue.SimpleQueue()
        closable = [Closable(), Closable()]
        for session in [*closable, object()]:  # a session without close() is left alone
            pool.put(session)
        monkeypatch.setattr(_http, "_pool", pool)
        _http._close_pool()
        assert all(s.closed for s in closable)
        assert pool.empty()

    def test_new_session_impersonates_a_browser(self):
        """The real factory builds a curl_cffi session (no request is made)."""
        assert isinstance(_http._new_session(), _http._requests.Session)

    @pytest.mark.parametrize("symbol", ["A/B", "A?range=max#", "^GSPC"])
    def test_symbol_is_one_escaped_path_segment(self, symbol):
        """Reserved characters in a symbol are percent-encoded and cannot alter the request URL."""
        urls = []

        class Recorder:
            """Record the requested URL and answer with a valid chart."""

            def get(self, url, *, params, timeout):
                """Keep the URL; return one bar."""
                urls.append(url)
                return FakeResponse(200, chart_payload([JAN2]))

        _http.get_chart(symbol, {}, session=Recorder())
        base, segment = urls[0].rsplit("/", 1)
        assert base == "https://query2.finance.yahoo.com/v8/finance/chart"
        assert not set("/?#") & set(segment)
        assert unquote(segment) == symbol

    def test_index_symbol_round_trips(self):
        """A ``^``-style index symbol is fetched and labelled unchanged."""
        session = FakeSession({"^GSPC": chart_payload([JAN2])})
        df = yh.Ticker("^gspc", session=session).history()
        assert df["ticker"].to_list() == ["^GSPC"]
        assert session.calls[0][0] == "^GSPC"


class TestTicker:
    """The single-symbol Ticker API."""

    def test_normalises_symbol(self):
        """Symbols are stripped and upper-cased; blank ones are rejected."""
        assert yh.Ticker(" aapl ").symbol == "AAPL"
        assert repr(yh.Ticker("aapl")) == "Ticker('AAPL')"
        with pytest.raises(ValueError, match="must not be empty"):
            yh.Ticker("  ")

    def test_history(self):
        """history() requests the given period and parses the bars."""
        session = FakeSession({"AAPL": chart_payload([JAN2, JAN3])})
        df = yh.Ticker("AAPL", session=session).history(period="5d")
        assert df.height == 2
        assert session.calls[0][1]["range"] == "5d"

    @MALFORMED_RESULTS
    def test_malformed_result_is_a_response_error(self, payload):
        """A result whose fields have the wrong shape raises ResponseError, chained to the parser's error."""
        session = FakeSession({"AAPL": payload})
        with pytest.raises(yh.ResponseError, match="HTTP 200: malformed chart payload") as info:
            yh.Ticker("AAPL", session=session).history(period="5d")
        assert info.value.status == 200
        assert info.value.__cause__ is not None

    def test_request_settings_reach_the_http_layer(self, backoff_sleeps):
        """timeout, retries and backoff given to Ticker are used for its requests."""
        sleeps = backoff_sleeps
        session = FakeSession({"AAPL": [FakeResponse(429, {})] * 5 + [chart_payload([JAN2])]})
        ticker = yh.Ticker("AAPL", session=session, timeout=5.0, retries=5, backoff=0.1)
        assert ticker.history().height == 1  # the default of 3 retries would have given up
        assert len(session.calls) == 6
        assert sleeps == pytest.approx([0.1, 0.2, 0.4, 0.8, 1.6])
        assert session.timeouts == [5.0] * 6

    @pytest.mark.parametrize(
        ("setting", "match"),
        [
            ({"timeout": 0}, "timeout must be positive"),
            ({"timeout": -1.0}, "timeout must be positive"),
            ({"retries": -1}, "retries must not be negative"),
            ({"backoff": -1.0}, "backoff must not be negative"),
        ],
    )
    def test_rejects_invalid_request_settings(self, setting, match):
        """Invalid timeout, retries or backoff raise ValueError before any request."""
        session = FakeSession({"AAPL": chart_payload([JAN2])})
        with pytest.raises(ValueError, match=match):
            yh.Ticker("AAPL", session=session, **setting)
        assert session.calls == []

    @pytest.mark.parametrize(
        ("setting", "match"),
        [
            ({"timeout": "5"}, "timeout must be a number"),
            ({"timeout": True}, "timeout must be a number"),
            ({"backoff": None}, "backoff must be a number"),
            ({"retries": 1.5}, "retries must be an integer"),
            ({"retries": True}, "retries must be an integer"),
            ({"retries": "3"}, "retries must be an integer"),
        ],
    )
    def test_rejects_request_settings_of_the_wrong_type(self, setting, match):
        """Request settings of the wrong type raise TypeError before any request."""
        session = FakeSession({"AAPL": chart_payload([JAN2])})
        with pytest.raises(TypeError, match=match):
            yh.Ticker("AAPL", session=session, **setting)
        assert session.calls == []

    def test_dividends_and_splits_use_full_range(self):
        """Corporate actions are fetched over the full history."""
        events = {"dividends": {"1": {"amount": 0.5, "date": JAN2}}}
        session = FakeSession({"AAPL": chart_payload([JAN2], events=events)})
        ticker = yh.Ticker("AAPL", session=session)
        assert ticker.dividends()["dividend"].to_list() == [0.5]
        assert ticker.splits().is_empty()
        assert all(params["range"] == "max" for _, params in session.calls)

    def test_dividends_and_splits_share_one_request(self):
        """The full-history events payload is fetched once per Ticker."""
        session = FakeSession({"AAPL": chart_payload([JAN2])})
        ticker = yh.Ticker("AAPL", session=session)
        ticker.dividends()
        ticker.splits()
        assert len(session.calls) == 1


class TestDownload:
    """The multi-symbol download API."""

    def test_stacks_long_frame(self):
        """Symbols are de-duplicated and stacked, sorted by ticker."""
        session = FakeSession({"MSFT": chart_payload([JAN2, JAN3]), "AAPL": chart_payload([JAN2])})
        df = yh.download("msft, aapl msft", session=session)
        assert df["ticker"].to_list() == ["AAPL", "MSFT", "MSFT"]
        assert len(session.calls) == 2  # de-duplicated

    def test_threaded_by_default(self, session_factory):
        """Without a session, requests run concurrently on pooled sessions."""
        df = yh.download(["AAPL", "MSFT"], max_workers=4)
        assert sorted(df["ticker"].to_list()) == ["AAPL", "MSFT"]

    def test_consecutive_downloads_reuse_sessions(self, session_factory):
        """A second download() reuses the pooled session instead of creating one."""
        yh.download(["AAPL", "MSFT", "IBM"], max_workers=1)
        assert session_factory.created == 1
        yh.download(["AAPL", "MSFT", "IBM"], max_workers=1)
        assert session_factory.created == 1

    def test_concurrent_downloads_never_share_a_session(self, session_factory):
        """With 8 workers no session serves two threads at once, and the pool caps creation at 8."""
        symbols = [f"S{i}" for i in range(16)]
        for _ in range(2):
            df = yh.download(symbols, max_workers=8, raise_errors=True)
            assert df["ticker"].n_unique() == 16
        assert 1 <= session_factory.created <= 8  # 32 requests, at most 8 sessions

    def test_request_settings_reach_every_symbol(self, monkeypatch):
        """timeout, retries and backoff given to download() are used for every symbol."""
        monkeypatch.setattr(_http.time, "sleep", lambda s: None)
        throttled = [FakeResponse(429, {})] * 5
        session = FakeSession(
            {"AAPL": [*throttled, chart_payload([JAN2])], "MSFT": [*throttled, chart_payload([JAN3])]}
        )
        df = yh.download(["AAPL", "MSFT"], session=session, timeout=5.0, retries=5, backoff=0.0)
        assert sorted(df["ticker"].unique().to_list()) == ["AAPL", "MSFT"]
        assert len(session.calls) == 12
        assert set(session.timeouts) == {5.0}

    @pytest.mark.parametrize(
        ("setting", "match"),
        [
            ({"timeout": 0}, "timeout must be positive"),
            ({"retries": -1}, "retries must not be negative"),
            ({"backoff": -1.0}, "backoff must not be negative"),
        ],
    )
    def test_rejects_invalid_request_settings(self, setting, match):
        """Invalid settings fail up front, before any symbol is requested."""
        session = FakeSession({"AAPL": chart_payload([JAN2]), "MSFT": [FakeResponse(429, {}), chart_payload([JAN3])]})
        with pytest.raises(ValueError, match=match):
            yh.download(["AAPL", "MSFT"], session=session, **setting)
        assert session.calls == []

    def test_failure_warns_and_skips(self):
        """A failing symbol is skipped with a warning."""
        session = FakeSession({"AAPL": chart_payload([JAN2]), "NOPE": FakeResponse(404, NOT_FOUND)})
        with pytest.warns(UserWarning, match="skipping NOPE"):
            df = yh.download(["AAPL", "NOPE"], session=session)
        assert df["ticker"].unique().to_list() == ["AAPL"]

    def test_network_failure_warns_and_skips(self, backoff_sleeps):
        """A symbol whose request fails at the transport level is skipped, not fatal."""
        session = FakeSession({"AAPL": chart_payload([JAN2]), "MSFT": OSError("Connection reset")})
        with pytest.warns(UserWarning, match="skipping MSFT: MSFT: network error"):
            df = yh.download(["AAPL", "MSFT"], session=session)
        assert df["ticker"].unique().to_list() == ["AAPL"]

    def test_malformed_payload_warns_and_skips(self):
        """A symbol whose response body is not a chart object is skipped, not fatal."""
        session = FakeSession({"AAPL": chart_payload([JAN2]), "MSFT": FakeResponse(200, None)})
        with pytest.warns(UserWarning, match="skipping MSFT: MSFT: HTTP 200: malformed chart payload"):
            df = yh.download(["AAPL", "MSFT"], session=session)
        assert df["ticker"].unique().to_list() == ["AAPL"]

    @pytest.mark.parametrize(
        "response",
        [ERROR_IS_A_STRING, _quote_is_null(), _short_columns()],
        ids=["error-is-a-string", "null-quote", "short"],
    )
    def test_malformed_result_warns_and_skips(self, backoff_sleeps, response):
        """A symbol whose chart data has the wrong shape is skipped, and the others are still returned."""
        session = FakeSession({"AAPL": chart_payload([JAN2]), "MSFT": response})
        with pytest.warns(UserWarning, match="skipping MSFT: MSFT: HTTP"):
            df = yh.download(["AAPL", "MSFT"], session=session)
        assert df["ticker"].unique().to_list() == ["AAPL"]

    def test_failure_raises_when_asked(self):
        """raise_errors=True propagates the failure."""
        session = FakeSession({"NOPE": FakeResponse(404, NOT_FOUND)})
        with pytest.raises(yh.TickerNotFoundError):
            yh.download("NOPE", session=session, raise_errors=True)

    def test_raise_errors_cancels_requests_not_yet_started(self):
        """The first failure is raised at once, and requests still queued are cancelled.

        The single worker is held by a blocker, so the queued request cannot start
        while the failure is raised; that keeps the test free of timing races.
        """
        release = threading.Event()
        failed: Future = Future()
        failed.set_result(yh.TickerNotFoundError("NOPE"))
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            blocker = pool.submit(release.wait)
            queued = pool.submit(lambda: pytest.fail("a cancelled request ran"))
            with pytest.raises(yh.TickerNotFoundError):
                _download._raise_first_failure(pool, [failed, queued])
            assert queued.cancelled()
        finally:
            release.set()
            pool.shutdown(wait=True)
        assert blocker.done()

    def test_raise_errors_without_failures_returns_every_symbol(self):
        """raise_errors=True changes nothing when every symbol succeeds."""
        session = FakeSession({"AAPL": chart_payload([JAN2]), "MSFT": chart_payload([JAN3])})
        df = yh.download(["AAPL", "MSFT"], session=session, raise_errors=True)
        assert df["ticker"].to_list() == ["AAPL", "MSFT"]

    def test_all_failed_gives_empty_frame(self):
        """If every symbol fails the result is empty but keeps its columns."""
        session = FakeSession({"NOPE": FakeResponse(404, NOT_FOUND)})
        with pytest.warns(UserWarning, match="skipping NOPE"):
            df = yh.download("NOPE", session=session)
        assert df.is_empty()
        assert df.columns[:2] == ["ticker", "date"]

    def test_mixed_timezones_intraday_become_utc(self):
        """Intraday frames on different time zones are unified in UTC."""
        session = FakeSession(
            {
                "AAPL": chart_payload([JAN2], adjclose=False),
                "SAP.DE": chart_payload([JAN2], tz="Europe/Berlin", adjclose=False),
            }
        )
        df = yh.download(["AAPL", "SAP.DE"], period="5d", interval="5m", session=session)
        assert df.schema["timestamp"] == pl.Datetime("us", "UTC")
        assert df["timestamp"].unique().to_list() == [dt.datetime(2024, 1, 2, 14, 30, tzinfo=dt.UTC)]

    def test_same_timezone_intraday_kept_local(self):
        """Intraday frames sharing a time zone keep it."""
        session = FakeSession({"AAPL": chart_payload([JAN2]), "MSFT": chart_payload([JAN3])})
        df = yh.download(["AAPL", "MSFT"], interval="1h", session=session)
        assert df.schema["timestamp"] == pl.Datetime("us", "America/New_York")

    def test_validates_before_requesting(self):
        """Bad arguments fail before any request is made."""
        session = FakeSession({})
        with pytest.raises(ValueError, match="use 15m"):
            yh.download("AAPL", interval="30m", session=session)
        with pytest.raises(ValueError, match="no tickers"):
            yh.download(" , ", session=session)
        assert session.calls == []


@pytest.mark.live
def test_live_round_trip():
    """Download real data from Yahoo (opt in with ``-m live``)."""
    df = yh.download(["AAPL", "MSFT", "^GSPC"], period="5d")  # ^GSPC is sent percent-encoded
    assert set(df["ticker"]) == {"AAPL", "MSFT", "^GSPC"}
    assert df["close"].null_count() == 0
    assert yh.Ticker("AAPL").splits().height >= 5

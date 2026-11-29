"""Network errors: telling a blip from a real failure, retrying through blips, and
describing errors without leaking secrets. Shared by trader.py and crypto_bot.py.

The Mac often starts a scheduled run the moment it wakes, seconds before Wi-Fi is back,
so the first request fails a DNS lookup. That isn't a crash: wait and try again. Only
errors a retry can't fix (bad keys, a rejected order, a bug) should stop a run.

requests puts the full URL in its error messages, and a Discord webhook's URL is its
password, so anything logged about a failed request goes through describe() first.

alpaca-py sends every request with no timeout, so a connection that stalls (Wi-Fi dropping
mid-request, a socket left half-open by sleep) waits forever: the run never ends, and launchd
skips every later run while it hangs. It also resends any request answered 429 or 504, orders
included, and a 504 can come after Alpaca accepted the order. safe_client() fixes both: stalls
become Timeout errors and nothing is resent behind our back; Retrying retries reads itself.
"""
import time

import requests

RETRY_DELAYS = (5, 15, 60)                       # seconds between attempts, ~80 s in all
TRANSIENT_STATUS = {408, 429, 500, 502, 503, 504}
TIMEOUT = (10, 30)                               # seconds to connect, seconds of silence mid-reply


def status_code(exc):
    """The HTTP status behind an error (requests or Alpaca's APIError), else None."""
    try:
        code = getattr(exc, 'status_code', None)
        if code is None and getattr(exc, 'response', None) is not None:
            code = exc.response.status_code
        return int(code) if code is not None else None
    except Exception:
        return None


def is_transient(exc):
    """True for errors that retrying can fix: no connection, DNS, timeouts, 429 and 5xx."""
    for e in (exc, exc.__cause__):
        if isinstance(e, (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError,
                          ConnectionError, TimeoutError)):
            return True
        if e is not None and status_code(e) in TRANSIENT_STATUS:
            return True
    return False


def describe(exc):
    """'<ExceptionType>' plus a short reason, with no URL in it: safe to log or alert."""
    name = type(exc).__name__
    text = str(exc)
    if isinstance(exc, (requests.Timeout, TimeoutError)):
        return f'{name} (timed out)'
    if any(s in text for s in ('NameResolutionError', 'nodename nor servname', 'Name or service not known',
                               'Temporary failure in name resolution', 'getaddrinfo failed')):
        return f'{name} (DNS lookup failed: no internet?)'
    if isinstance(exc, (requests.ConnectionError, ConnectionError)):
        return f'{name} (could not connect)'
    code = status_code(exc)
    return f'{name} (HTTP {code})' if code else name


def safe_client(client, timeout=TIMEOUT):
    """An Alpaca client whose requests time out and are never resent by alpaca-py itself.

    A timed-out read is retried by Retrying like any blip. A timed-out order is not: like
    any lost order reply it stops the run, and the next run re-syncs from Alpaca.
    """
    client._retry = 0                    # alpaca-py would resend a 429/504'd order, buying twice
    session = client._session
    send = session.request

    def request(method, url, **kwargs):
        kwargs.setdefault('timeout', timeout)
        return send(method, url, **kwargs)

    session.request = request
    return client


def with_retries(call, log, what, delays=RETRY_DELAYS):
    """call() until it works, waiting `delays` between tries on a network blip. Any other
    error, or a blip that outlasts the delays, is raised as is."""
    for attempt, delay in enumerate((*delays, None), start=1):
        try:
            return call()
        except Exception as e:
            if delay is None or not is_transient(e):
                raise
            log.warning(f"{what}: {describe(e)}, retrying in {delay}s ({attempt}/{len(delays)})")
            time.sleep(delay)


class Retrying:
    """An Alpaca client whose read calls (get_*) ride out network blips.

    Order calls (submit, cancel, replace) are deliberately not retried: an order whose
    reply was lost may still have reached Alpaca, and sending it again could buy twice.
    If one fails the run stops, and the next run re-syncs from what Alpaca actually holds.
    """

    def __init__(self, client, log, delays=RETRY_DELAYS):
        self._client, self._log, self._delays = client, log, delays

    def __getattr__(self, name):
        attr = getattr(self._client, name)
        if not (name.startswith('get_') and callable(attr)):
            return attr
        return lambda *a, **kw: with_retries(lambda: attr(*a, **kw), self._log, name, self._delays)

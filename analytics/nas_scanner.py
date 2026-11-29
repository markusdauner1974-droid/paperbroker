"""Read the NAS scanner's published stock snapshots."""

import json
import os
import sys
import time
from getpass import getpass
from http.cookiejar import CookieJar
from threading import RLock
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)

SECRET_FILE = "/run/secrets/nas_password"
PASSWORD_ENV = "AKTIENANALYSE_NAS_PASSWORD"
# The scanner's address: in manual operation the known one in the home network, in production
# through AKTIENANALYSE_NAS_URL. Both are the same string, kept in one place.
DEFAULT_ORIGIN = "http://192.168.178.10:8089"
# How long a refused sign-in is remembered. Without it a wrong password would be sent once per
# request - every request that finds 401 tries to sign in, and a page with twenty calls would
# hammer the scanner twenty times.
SIGN_IN_COOLDOWN_SECONDS = 60


def configured_password():
    """The password for unattended operation, or ``None``.

    Order: the mounted file first, then the environment variable. Both ways are
    meant for containers where nobody can type; entering it at the terminal stays
    the third way (see ``connect``).

    The value is NOT logged, not printed and not put into an error message - a
    password in a log line is a password written down.
    """
    try:
        with open(SECRET_FILE, encoding="utf-8") as handle:
            value = handle.read().strip()
    except OSError:
        value = ""
    if not value:
        value = (os.environ.get(PASSWORD_ENV) or "").strip()
    return value or None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class NasScanner:
    def __init__(self, origin):
        url = urlsplit(origin)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.path not in {"", "/"}
            or url.query
            or url.fragment
        ):
            raise ValueError("Die NAS-Adresse muss aus Protokoll, Host und optionalem Port bestehen.")
        self.origin = origin.rstrip("/")
        self.opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPCookieProcessor(CookieJar()))
        # Reentrant: a sign-in runs while the caller already holds the lock.
        self.lock = RLock()
        # Number of sign-in attempts, refused ones included. A request that fails with 401
        # carries the number it was sent with, so a burst of requests on an expired session
        # signs in once, not once each - and a wrong password is not sent once per request.
        self.sessions = 0
        #: Monotonic time of the last refusal, or ``None`` while the password works.
        self.refused_at = None

    def _open(self, path, body):
        """Hand one request to the scanner and return the session count plus the response.

        The lock guards the opener and its cookie jar, not the body: holding it
        across the read would queue every scanner request behind the slowest
        response in flight.
        """
        data = json.dumps(body).encode() if body is not None else None
        req = Request(self.origin + "/api/v1/" + path, data=data,
                      headers={"Content-Type": "application/json"} if data else {})
        with self.lock:
            return self.sessions, self.opener.open(req, timeout=8)

    def _read(self, opened, expected):
        with opened as response:
            raw = response.read(3_000_001)
        if len(raw) > 3_000_000:
            raise ValueError("Die NAS-Antwort ist zu groß.")
        result = json.loads(raw)
        if not isinstance(result, expected):
            raise ValueError("Unerwartetes Antwortformat vom NAS.")
        return result

    def request_json(self, path, body=None, *, expected=dict):
        """One call against the scanner, with a single sign-in when the session has expired.

        The scanner's session is a signed cookie that expires after 24 h by default, and a
        restart of the scanner changes the secret it was signed with. Without a second sign-in
        every later request stays at 401 and the page can only report a dead session - so the
        expiry is repaired here, and the request is repeated exactly once. A refused password
        therefore cannot become a loop: the second 401 is handed to the caller.
        """
        sessions = self.sessions
        try:
            sessions, opened = self._open(path, body)
            return self._read(opened, expected)
        except HTTPError as error:
            if error.code not in (401, 403) or path.startswith("auth/"):
                error.close()
                raise
            try:
                self.sign_in(seen=sessions)
            except (ValueError, HTTPError) as refusal:
                # No password source, or the scanner refused it: the honest reason goes to the
                # log, the caller's answer stays the 401 it already was. A refusal carries an
                # HTTPError of its own when the sign-in endpoint answered - it is closed here
                # and never handed on, so callers keep branching on the original code.
                if isinstance(refusal, HTTPError) and refusal is not error:
                    refusal.close()
                print(f"NAS sign-in failed ({refusal}).", flush=True)
                error.close()
                raise error from None
            error.close()
            _, opened = self._open(path, body)
            return self._read(opened, expected)

    def search(self, query):
        return self.request_json("stocks/search?" + urlencode({"q": query, "limit": 20}), expected=list)

    def histories(self, symbols):
        try:
            return self.batch("history", {"symbols": symbols, "period": "5y"})
        except HTTPError as error:
            if error.code not in (404, 405):
                raise
            error.close()
        data = {}
        for symbol in symbols:
            try:
                data[symbol] = self.request_json(
                    "stocks/" + quote(symbol, safe="") + "/history?period=5y", expected=list)
            except HTTPError as error:
                if error.code != 404:
                    raise
                error.close()
        return data

    def fundamentals(self, symbols):
        try:
            return self.batch("fundamentals", {"symbols": symbols})
        except HTTPError as error:
            if error.code not in (404, 405):
                raise
            error.close()
        data = {}
        for symbol in symbols:
            try:
                dashboard = self.request_json("stocks/" + quote(symbol, safe="") + "/decision-dashboard")
            except HTTPError as error:
                if error.code != 404:
                    raise
                error.close()
                continue
            raw = dashboard.get("fundamentals")
            if dashboard.get("symbol") == symbol and isinstance(raw, dict):
                data[symbol] = raw
        return data

    def batch(self, endpoint, body):
        response = self.request_json("stocks/" + endpoint + "/batch", body)
        data = response.get("data")
        if not isinstance(data, dict):
            raise ValueError("Der NAS-Sammelabruf enthält keine gültige Datenliste.")
        return data

    def connect(self):
        status = self.request_json("auth/status")
        if not status.get("required") or status.get("authenticated"):
            return
        if not status.get("configured"):
            raise ValueError("Die NAS-Anmeldung ist noch nicht eingerichtet.")
        self.sign_in()

    def sign_in(self, seen=None):
        """Sign in with the configured password - one attempt at a time.

        ``seen`` is the attempt count the failed request carried: if another request has
        started a sign-in since, this call has nothing left to do, and the caller repeats its
        request with the cookie that is now fresh. Attempts are counted, not only successes -
        otherwise a burst of requests on a refused password would send that password once per
        request. A refusal is remembered for ``SIGN_IN_COOLDOWN_SECONDS``.
        """
        with self.lock:
            if seen is not None and self.sessions != seen:
                return
            now = time.monotonic()
            if self.refused_at is not None and now - self.refused_at < SIGN_IN_COOLDOWN_SECONDS:
                raise ValueError("NAS-Anmeldung wird abgelehnt; der nächste Versuch folgt später.")
            self.sessions += 1
            try:
                # The mounted file first, then the environment variable, the keyboard last: in a
                # container there is nobody who could type.
                password = configured_password()
                if password is None:
                    if not sys.stdin or not sys.stdin.isatty():
                        raise ValueError("NAS-Anmeldung ohne Passwort-Quelle: weder "
                                         + SECRET_FILE + " noch " + PASSWORD_ENV + " gesetzt.")
                    password = getpass("Stock-Scanner-Passwort für " + self.origin
                                       + " (Eingabe verborgen): ")
                if not password:
                    raise ValueError("NAS-Anmeldung übersprungen.")
                result = self.request_json("auth/login", {"password": password})
            except (ValueError, HTTPError):
                self.refused_at = time.monotonic()
                raise
            if not result.get("authenticated"):
                self.refused_at = time.monotonic()
                raise ValueError("NAS-Anmeldung fehlgeschlagen.")
            self.refused_at = None

    def industry_group(self, chart):
        name = chart.get("ibd_industry_group")
        market = chart.get("market")
        if not isinstance(name, str) or not name.strip() or not isinstance(market, str) or not market:
            return None
        result = {"name": name, "market": market, "rank": chart.get("ibd_group_rank"), "symbols": []}
        query = urlencode({"group": name, "market": market, "days": 14})
        try:
            detail = self.request_json("groups/rankings/detail?" + query)
        except (URLError, OSError, ValueError):
            return result
        if detail.get("industry_group") != name:
            return result
        result.update({
            "rank": detail.get("current_rank", result["rank"]),
            "count": detail.get("num_stocks"),
            "symbols": list(dict.fromkeys(item["symbol"] for item in (detail.get("stocks") or [])
                                         if isinstance(item, dict) and isinstance(item.get("symbol"), str))),
        })
        return result

    def snapshot(self, symbol):
        try:
            payload = self.request_json("stocks/" + quote(symbol, safe="") + "/decision-dashboard")
        except HTTPError as error:
            if error.code in (401, 403):
                return {"status": "signed_out", "message": "Die Anmeldung am NAS-Scanner wird abgelehnt. "
                                                            "Bitte das NAS-Passwort der Aktienanalyse prüfen."}
            if error.code == 404:
                return {"status": "missing",
                        "message": "Für diesen Ticker fehlt ein NAS-Snapshot oder die NAS-Version "
                                   "unterstützt diese API nicht."}
            raise
        if payload.get("symbol") != symbol:
            raise ValueError("Der Snapshot gehört zu einem anderen Ticker.")

        def pick(section, *keys):
            if not isinstance(section, dict):
                return {}
            return {key: section[key] for key in keys if key in section}

        chart = (payload.get("chart") or {}).get("chart_data") or {}
        group = self.industry_group(chart)
        return {
            "status": "ready",
            "industry_group": group,
            "symbol": symbol,
            "as_of_date": payload.get("as_of_date"),
            "degraded": payload.get("degraded_reasons") or [],
            "fundamentals": pick(payload.get("fundamentals"), "pe_ratio", "peg_ratio",
                                 "eps_current", "profit_margin", "field_provenance",
                                 "institutional_ownership"),
            "technicals": pick(payload.get("technicals"), "current_price", "ma_50",
                               "ma_150", "ma_200", "high_52w", "low_52w"),
            "scan": pick(chart, "scan_date", "rs_rating", "rs_rating_1m", "rs_rating_3m",
                         "rs_rating_12m", "eps_rating", "stage", "adr_percent",
                         "minervini_score", "canslim_score", "vcp_detected", "vcp_pivot"),
            "decision": pick(payload.get("decision_summary"), "composite_score", "composite_method",
                             "screeners_passed", "screeners_total"),
            "events": pick(payload.get("event_risk"), "next_earnings_date", "beat_count_last_4",
                           "miss_count_last_4", "recent_earnings_count"),
            "peers": [item["symbol"] for item in (payload.get("peers") or [])[:8]
                      if isinstance(item, dict) and isinstance(item.get("symbol"), str)],
            "currency": ((payload.get("fundamentals") or {}).get("fx_metadata") or {}).get("from_currency"),
        }

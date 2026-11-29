"""The stock analysis as a page **inside** this program — not a second service.

The analysis (folder ``analytics/``) is Python code like the rest: it is loaded
here and served under ``/qualitaet/``. No proxy, no second container, no image of
its own — one process, one port, one source tree.

It still starts on its own (``python3 analytics/app.py``, port 8766): the same
files, the same code, just a different entry point.

Layout:

* ``page()`` serves the interface (``analytics/index.html``) and injects the
  path prefix it runs under.
* ``api(name)`` maps the former ``/api/...`` paths of the block onto its
  functions. The arithmetic stays wherever it was delivered; only the dispatcher
  that ``app.py`` used to carry lives here.
* The NAS scanner (xang) is optional: ``AKTIENANALYSE_NAS_URL`` set means it is
  used, otherwise the analysis answers from Yahoo Finance and says so.
"""

from __future__ import annotations

import importlib.util
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError

from flask import Response, jsonify, request

# The folder holding the delivered code, next to this package.
AKT_DIR = Path(__file__).resolve().parents[2] / "analytics"
NAS_URL_ENV = "AKTIENANALYSE_NAS_URL"
PAGE_PATH = "/qualitaet"
#: How long a failed sign-in keeps the analysis on Yahoo Finance before it tries again. A
#: scanner that was still starting when the container came up must not cost the whole run.
NAS_RETRY_SECONDS = 60

# The page wears the same type as the funnel: Oswald for headings, Instrument Sans for text,
# Martian Mono for labels and numbers. The files already ship for the funnel, so they are served
# from there instead of being copied - one source, and no request leaves the LAN.
FONT_DIR = Path(__file__).resolve().parents[1] / "static" / "fonts"
FONT_NAME = re.compile(r"[a-z0-9-]+\.woff2")
#: Placeholder in index.html, replaced with the prefix the page runs under.
ASSET_BASE = "__ASSET_BASE__"

# The same pattern the delivered program uses (analytics/app.py): a narrower
# one here would reject tickers the standalone entry point happily serves.
SYMBOL = re.compile(r"[A-Z0-9.^=\-]{1,24}")

_lock = threading.Lock()
_module = None
_nas = None
#: Monotonic time of the last sign-in attempt. Negative means "never tried": ``0.0`` would
#: look like a real timestamp on a host that booted less than one cooldown ago, and the very
#: first request would then skip the scanner.
_nas_tried = -NAS_RETRY_SECONDS


def _akt():
    """The delivered program as a module, loaded once.

    It is called ``app`` and would collide with anything else of that name, hence a
    module name of its own. Its folder goes onto the import path because it imports
    its neighbours by bare name (``from nas_scanner import ...``); that is the state
    it was delivered in, and nothing about that is changed.
    """
    global _module
    with _lock:
        if _module is None:
            if str(AKT_DIR) not in sys.path:
                sys.path.insert(0, str(AKT_DIR))
            spec = importlib.util.spec_from_file_location("analytics_app", AKT_DIR / "app.py")
            if spec is None or spec.loader is None:
                raise RuntimeError(f"analytics is not readable: {AKT_DIR}")
            module = importlib.util.module_from_spec(spec)
            sys.modules["analytics_app"] = module
            spec.loader.exec_module(module)
            _module = module
    return _module


def nas():
    """The NAS scanner, if an address is configured — connected once per attempt.

    A failed sign-in stops nothing here: the analysis then answers from Yahoo
    Finance, and the source line on the page says so. It is not the end either: after
    ``NAS_RETRY_SECONDS`` the next request tries again, because a scanner that was
    still starting when this process came up would otherwise be lost for the whole
    lifetime of the container. A scanner that is connected keeps its session inside
    ``NasScanner``, which signs in again on its own when the cookie expires.

    The address is claimed under the lock and the connection is made outside it:
    a network round trip behind a process-wide mutex would queue every request of
    the cold start behind the slowest thing in the process. Whoever loses the race
    answers from Yahoo Finance for that one request and finds the scanner in place
    on the next.
    """
    global _nas, _nas_tried
    with _lock:
        if _nas is not None:
            return _nas
        now = time.monotonic()
        if now - _nas_tried < NAS_RETRY_SECONDS:
            return None
        _nas_tried = now
    address = (os.environ.get(NAS_URL_ENV) or "").strip()
    if not address:
        return None
    if str(AKT_DIR) not in sys.path:
        sys.path.insert(0, str(AKT_DIR))
    try:
        from nas_scanner import NasScanner

        scanner = NasScanner(address)
        scanner.connect()
    except (URLError, OSError, ValueError, EOFError, HTTPException) as error:
        print(f"NAS source unavailable ({error}). Continuing without NAS.", flush=True)
        return None
    with _lock:
        _nas = scanner
    return scanner


def page() -> Response:
    """The interface, with the path prefix injected."""
    html = (AKT_DIR / "index.html").read_text(encoding="utf-8").replace(ASSET_BASE, PAGE_PATH)
    start = html.find("<html")
    end = html.find(">", start) if start >= 0 else -1
    if start >= 0 and end >= 0:
        injection = f'<script>window.AKT_BASE_PATH="{PAGE_PATH}"</script>'
        html = html[:end + 1] + injection + html[end + 1:]
    return Response(html, content_type="text/html; charset=utf-8")


def _error(message: str, status: int = 400, suggestion: str | None = None,
           suggestions: list | None = None):
    answer: dict[str, object] = {"error": message}
    if suggestion:
        # The page can offer the ticker instead of only naming it.
        answer["suggestion"] = suggestion
    if suggestions:
        answer["suggestions"] = suggestions
    return jsonify(answer), status


def _query() -> str:
    return (request.args.get("q") or "").strip()


def _symbols(maximum: int) -> list[str]:
    symbols = list(dict.fromkeys(_query().upper().split(",")))
    if len(symbols) > maximum or any(not SYMBOL.fullmatch(symbol) for symbol in symbols):
        raise ValueError(f"Bitte bis zu {maximum} gültige Börsenticker eingeben.")
    return symbols


def _one() -> str:
    symbols = _symbols(5)
    if len(symbols) != 1:
        raise ValueError("Bitte genau einen Ticker auswählen.")
    return symbols[0]


def _bucket() -> int:
    return int(time.time() // 900)


def fonts_css() -> Response:
    """The @font-face rules; their relative urls land on the route below.

    A missing file answers 404 like a missing font does: the page then falls back to the
    system fonts, which is readable — a 500 on a stylesheet would not be.
    """
    rules = FONT_DIR.parent / "fonts.css"
    if not rules.is_file():
        return Response("", status=404)
    return Response(rules.read_text(encoding="utf-8"),
                    content_type="text/css; charset=utf-8",
                    headers={"Cache-Control": "public, max-age=604800"})


def font(name: str) -> Response:
    """One self-hosted woff2 file, but only the ones that are actually there."""
    if not FONT_NAME.fullmatch(name) or not (FONT_DIR / name).is_file():
        return Response("", status=404)
    return Response((FONT_DIR / name).read_bytes(), content_type="font/woff2",
                    headers={"Cache-Control": "public, max-age=604800"})


def _with_quarters(akt, symbol: str, result: dict) -> dict:
    """The answer plus the twelve month growth from the second quarterly source.

    The delivered dispatcher (``analytics/app.py``) reads this where it answers ``/api/stock``; the
    embedded one calls the functions itself, so the step has to be repeated here or the page gets no
    ``ttm_growth`` at all and the two TTM rows and both financing rows stay empty. A new dict every
    time: ``stock()`` is cached, and writing into the cached object would hand that answer to every
    later caller.
    """
    extend = getattr(akt, "with_second_source", None)
    if extend is not None:
        return extend(symbol, result)
    # An embedded module from before that step still answers: the quarter table stays short, but the
    # endpoint keeps serving instead of turning an AttributeError into a 502 for every ticker.
    return {**result,
            "ttm_growth": akt.long_quarterly_growth(symbol, result.get("statements") or {})}


def api(name: str):
    """One data endpoint of the block, under the same name as before.

    Every answer is a complete JSON body built before it is handed to Flask, so
    there is no streaming here and a failure can still become a clean status code.
    """
    try:
        akt = _akt()
        scanner = nas()
        bucket = _bucket()

        if name == "search":
            text = _query()
            if not 1 <= len(text) <= 100:
                raise ValueError("Bitte einen Namen, Ticker oder eine ISIN eingeben.")
            # The bucket keys the per-listing cache; without it every lookup lands under the same
            # key and a currency or volume from weeks ago is served for good.
            return jsonify(akt.search(text, scanner, bucket))

        if name == "xang":
            if not SYMBOL.fullmatch(_query().upper()):
                raise ValueError("Bitte einen gültigen Börsenticker eingeben.")
            if scanner is None:
                return jsonify(status="disabled")
            try:
                return jsonify(scanner.snapshot(_query().upper()))
            except (URLError, ValueError, OSError):
                return _error("NAS-Snapshot momentan nicht abrufbar.", 502)

        if name == "statements":
            symbol = _one()
            cutoff = date.fromisoformat((request.args.get("cutoff") or "").strip()).isoformat()
            return jsonify(akt.statement_profile(symbol, cutoff, int(time.time() // 600)))

        if name == "stock-extra":
            symbol = _one()
            if scanner is None:
                raise ValueError("Die Ergänzung setzt ein NAS-Kursprofil voraus.")
            cutoff = date.fromisoformat((request.args.get("cutoff") or "").strip()).isoformat()
            currency = (request.args.get("currency") or "").strip()
            if currency and not re.fullmatch(r"[A-Z]{3}|GBp|ZAc", currency):
                raise ValueError("Die Notierungswährung ist ungültig.")
            history_only = (request.args.get("history_only") or "") == "1"
            return jsonify(akt.stock_extra(symbol, bucket, cutoff, currency, history_only))

        if name == "stock":
            symbol = _one()
            if scanner is not None:
                cached = akt.nas_stocks(scanner, [symbol], identify=True, bucket=bucket)
                if cached:
                    # A ticker can be in the scanner with fundamentals but without
                    # daily closes, and it carries no annual statements at all - the
                    # scanner keeps quotes and key figures, not balance sheets.
                    # Measured: SAP.DE answered with an empty statements object, so
                    # every row of "Bilanz und Zinslast" and both return groups stayed
                    # empty while the standalone answer had ten fiscal years, an EBIT
                    # of 10,76 billion and an interest expense of 492 million.
                    # The delivered dispatcher fills both gaps; without that the
                    # embedded answer is a different page for the same ticker.
                    # A copy, not the cached row itself: the store is shared.
                    result = dict(cached[0])
                    if not result.get("prices"):
                        result.update(prices=akt.prices(symbol, bucket),
                                      price_source="Yahoo Finance",
                                      quote_source="Yahoo Finance",
                                      issues=["Keine NAS-Tageskurse für diesen Ticker."])
                    if not any((result.get("statements") or {}).values()):
                        # The second source may be down while the scanner answers: that is no reason
                        # to throw away a row that has quotes and key figures, so a failed fetch
                        # counts as "no statements" and the row is served with that reason.
                        try:
                            full = akt.stock(symbol, bucket)
                        except (URLError, OSError, ValueError):
                            full = {}
                        except Exception as error:
                            # The scanner knows a paper the price source does not: that is a missing
                            # column on a row that already carries quotes, not an unknown ticker.
                            # Re-raised anything else - the handler above turns it into its answer.
                            if type(error).__name__ != "UnknownSymbol":
                                raise
                            full = {}
                        if any((full.get("statements") or {}).values()):
                            result["statements"] = full["statements"]
                            # The page keys on this label: without it nas_primary looks like a row
                            # whose statements are still coming, so it asks a second time and the
                            # supplement overwrites what just arrived.
                            if full.get("statements_source"):
                                result["statements_source"] = full["statements_source"]
                            result["data_gaps"] = result.get("data_gaps") or full.get("data_gaps") or []
                            info = dict(result.get("info") or {})
                            for key, value in (full.get("info") or {}).items():
                                if value not in (None, ""):
                                    info.setdefault(key, value)
                            result["info"] = info
                        else:
                            issues = list(result.get("issues") or [])
                            issues.append("Jahresabschlüsse fehlen.")
                            result["issues"] = issues
                    return jsonify(_with_quarters(akt, symbol, result))
                result = akt.stock(symbol, bucket)
                return jsonify(_with_quarters(akt, symbol, {
                    **result,
                    "issues": ["Keine NAS-Tageskurse für diesen Ticker.",
                               *result["issues"]]}))
            return jsonify(_with_quarters(akt, symbol, akt.stock(symbol, bucket)))

        if name == "stock-batch":
            symbols = _symbols(15)
            if scanner is not None:
                results = akt.nas_stocks(scanner, symbols, bucket=bucket)
                if results and (request.args.get("statements") or "") == "1":
                    statements_bucket = int(time.time() // 600)

                    def enrich(item):
                        try:
                            return akt.with_statements(item, statements_bucket)
                        except (URLError, OSError, ValueError):
                            return item

                    with ThreadPoolExecutor(max_workers=min(3, len(results))) as pool:
                        results = list(pool.map(enrich, results))
                return jsonify(stocks=results)

            def fetch(symbol):
                try:
                    return akt.stock(symbol, bucket)
                except Exception:
                    return None

            with ThreadPoolExecutor(max_workers=min(3, len(symbols))) as pool:
                return jsonify(stocks=[item for item in pool.map(fetch, symbols) if item])

        if name == "compare":
            symbols = _symbols(5)
            series = scanner.histories(symbols) if scanner is not None else None
            rows = ({symbol: akt.nas_rows(series.get(symbol)) for symbol in symbols}
                    if series is not None else {})
            jumpy = [symbol for symbol, values in rows.items() if akt.price_jumps(values)]
            fundamentals = {}
            if jumpy and scanner is not None:
                try:
                    fundamentals = scanner.fundamentals(jumpy)
                except (URLError, OSError, ValueError):
                    pass

            def price_series(symbol):
                try:
                    if series is not None:
                        values = rows[symbol]
                        if values:
                            raw = fundamentals.get(symbol)
                            info = akt.nas_info(raw, {}) if isinstance(raw, dict) else {}
                            return {"symbol": symbol,
                                    **akt.nas_price_series(symbol, values, info.get("currency"),
                                                           bucket)}
                        # The scanner tracks a fixed set of indices - the DAX and SPY - so an index
                        # of another market is not an error there, it is simply not its business.
                        # The comparison is the caller's question, so the other source is asked
                        # before the row is given up.
                        elsewhere = akt.prices(symbol, bucket)
                        if elsewhere:
                            return {"symbol": symbol, "prices": elsewhere,
                                    "price_source": "Yahoo Finance"}
                        return {"symbol": symbol,
                                "error": "Kursreihe fehlt im NAS-Bestand und bei Yahoo Finance."}
                    return {"symbol": symbol, "prices": akt.prices(symbol, bucket),
                            "price_source": "Yahoo Finance"}
                except Exception:
                    return {"symbol": symbol, "error": "Kursreihe fehlt."}

            with ThreadPoolExecutor(max_workers=len(symbols)) as pool:
                # "series" is the name the page expects.
                return jsonify({"series": list(pool.map(price_series, symbols))})

        return _error("Datenweg unbekannt.", 404)
    except ValueError as error:
        return _error(str(error))
    except HTTPError as error:
        message = ("Die Anmeldung am NAS-Scanner wird abgelehnt. Bitte das NAS-Passwort "
                   "der Aktienanalyse prüfen." if error.code in (401, 403)
                   else "Der NAS-Scanner konnte die Anfrage nicht beantworten.")
        error.close()
        return _error(message, 502)
    except (URLError, OSError):
        return _error("Die Datenquelle ist nicht erreichbar oder liefert für diesen "
                      "Ticker derzeit keine Daten.", 502)
    except Exception as error:
        if type(error).__name__ == "UnknownSymbol":
            # The source answered, it just does not know this ticker: a typo to correct, not an
            # outage. Matched by name because the class lives in the embedded module.
            return _error(str(error), 404, suggestion=getattr(error, "suggestion", None),
                          suggestions=getattr(error, "candidates", None))
        # The delivered dispatcher caught everything and answered 502 JSON; the page
        # reads json.error, so an escaping exception must not become a Flask 500 page.
        return _error("Die Datenquelle ist nicht erreichbar oder liefert für diesen "
                      "Ticker derzeit keine Daten.", 502)


def register(app) -> None:
    app.add_url_rule(PAGE_PATH + "/", endpoint="quality_page", view_func=page,
                     methods=["GET"], strict_slashes=False)
    app.add_url_rule(PAGE_PATH + "/api/<name>", endpoint="quality_api", view_func=api,
                     methods=["GET"])
    app.add_url_rule(PAGE_PATH + "/fonts.css", endpoint="quality_fonts_css", view_func=fonts_css,
                     methods=["GET"])
    app.add_url_rule(PAGE_PATH + "/fonts/<name>", endpoint="quality_font", view_func=font,
                     methods=["GET"])

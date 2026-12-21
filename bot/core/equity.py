"""Optional stock statistics. A missing/incompatible snapshot must not suppress a price chart."""
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from http.client import HTTPException
import json
import math
import re
import time
import urllib.parse
import urllib.request

from .finance import canonical

_JSON = re.compile(r'<script\b[^>]*\btype=["\']application/json["\'][^>]*>(.*?)</script>', re.I | re.S)


def parse_summary(page, symbol):
    """Read just the public quote summary, ignoring unrelated tickers on the same page."""
    for match in _JSON.finditer(page):
        raw = match[1]
        if "quoteSummary" not in raw:
            continue
        try:
            item = json.loads(raw)
            if "body" in item:
                if item.get("status") != 200:
                    continue
                item = json.loads(item["body"])
            for row in item["quoteSummary"]["result"]:
                if canonical(row["price"]["symbol"]) == canonical(symbol):
                    return row
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return None


@lru_cache(maxsize=24)
def public_summary(symbol, minute):
    """Cache only the selected public stock fields for this minute, not the page."""
    url = "https://finance.yahoo.com/quote/" + urllib.parse.quote(symbol, safe="") + "/key-statistics/"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0.0.0 Safari/537.36",
            "Accept": "text/html",
        },
    )
    with urllib.request.urlopen(req, timeout=4) as resp:
        page = resp.read(2_000_000).decode("utf8", "replace")
    result = parse_summary(page, symbol)
    if result:
        return {k: result.get(k) or {} for k in ("price", "summaryDetail", "defaultKeyStatistics")}
    return None


def _number(row, key, signed=False):
    val = row.get(key)
    if isinstance(val, dict):
        val = val.get("raw")
    if type(val) in (float, int) and math.isfinite(val) and (signed or val > 0):
        return val
    return None


def normalize(series, summary):
    """Use the chart price as the reference for both market values, never replace candles."""
    price = summary.get("price") or {}
    last = series["bars"][-1]
    if (
        price.get("quoteType") != "EQUITY"
        or canonical(price.get("symbol")) != series["symbol"]
        or not price.get("currency")
        or price["currency"] != series["currency"]
        or (series.get("exchange") and price.get("exchange") != series["exchange"])
    ):
        return None
    ts = _number(price, "regularMarketTime")
    value = _number(price, "regularMarketPrice")
    if not ts or not value or not math.isclose(last["close"], value, rel_tol=0.02):
        return None
    zone = timezone(timedelta(seconds=series["market_offset"]))
    if datetime.fromtimestamp(ts, zone).date().isoformat() != last["date"]:
        return None

    detail = summary.get("summaryDetail") or {}
    stats = summary.get("defaultKeyStatistics") or {}
    cap = _number(price, "marketCap") or _number(detail, "marketCap")
    units = _number(stats, "impliedSharesOutstanding") or _number(stats, "sharesOutstanding")
    floating = _number(stats, "floatShares")
    # Some dual listings report a different share class or a different ADS ratio.
    # Keep the published cap, but do not multiply inconsistent counts by the quote.
    if cap and units and not math.isclose(cap, units * value, rel_tol=0.015):
        units = floating = None
    if floating and (
        not (cap or units) or (units and floating > units) or (cap and floating * value > cap)
    ):
        floating = None
    pe = _number(detail, "trailingPE", signed=True)
    eps = _number(stats, "trailingEps", signed=True)
    loss = (eps is not None and eps < 0) or (pe is not None and pe < 0)
    pb = _number(stats, "priceToBook")
    # Small differences between quote and chart refreshes are normalized to the same last trade.
    scale = last["close"] / value
    if not (cap or units or floating or pe or pb or loss):
        return None
    return dict(
        market_cap=cap * scale if cap else None,
        float_cap=floating * last["close"] if floating else None,
        pe_ttm=pe * scale if pe and not loss else None,
        loss=loss,
        pb=pb * scale if pb else None,
        shares=units,
        float_shares=floating,
        asof=last["date"],
        currency=series["currency"],
    )


def snapshot(series):
    if (
        series.get("instrument") != "EQUITY"
        or series.get("is_macro")
        or series["bars"][-1]["date"] != series.get("latest_day")
    ):
        return None
    try:
        summary = public_summary(series["symbol"], int(time.time() // 60))
        return normalize(series, summary) if summary else None
    except (
        OSError,
        HTTPException,
        ValueError,
        AttributeError,
        KeyError,
        TypeError,
        OverflowError,
        RecursionError,
    ):
        return None

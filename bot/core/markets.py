"""Comparable close-to-close measurements. Volatility is per observation."""
import math
import sqlite3
import statistics
from .metrics import monitor


def observations(symbol, bars, source="", start="", end=""):
    prices = {}
    for bar in bars:
        date = str(bar.get("date", ""))[:10]
        if not date or (start and date < start) or (end and date > end):
            continue
        try:
            price = float(bar["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(price) and price > 0:
            prices[date] = price
    if len(prices) < 2:
        return {}
    dates = sorted(prices)
    closes = [prices[d] for d in dates]
    peak = closes[0]
    dd = 0.0
    for close in closes:
        peak = max(peak, close)
        dd = min(dd, 100*(close/peak-1))
    changes = [100*(b/a-1) for a, b in zip(closes, closes[1:])]
    result = dict(symbol=str(symbol or "—"), start=dates[0], end=dates[-1],
                  source=str(bars[-1].get("source") or source or "未标明"),
                  change=round((closes[-1]/closes[0]-1)*100, 2), drawdown=round(dd, 2),
                  volatility=round(statistics.stdev(changes), 2) if len(changes)>1 else None)
    if monitor.store:
        try:
            monitor.store.finance(result)
        except sqlite3.Error:
            monitor.failures += 1
    return result

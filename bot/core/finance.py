"""Calendar windows and split-only OHLCV normalization for the shared stock feed."""
from datetime import date, datetime, timedelta, timezone
import math
import calendar
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BJ = timezone(timedelta(hours=8))
IPO = re.compile(
    r"(?:自|从)?\s*(?:(?<![a-z])ipo(?![a-z])|上市(?=之|以|后|首日|至今|开始|起|当日|日))"
    r"(?:\s*(?:之后|以后|后|首日|以来|至今|开始|起|当日|日))*",
    re.I,
)
POST = re.compile(r"(?:最近一次|最后一次|本次|上次)?(?:拆股|拆分|分拆|拆细|拆細|拆股生效|合股)(?:完成|生效)?(?:以|之)?(?:后|後|以来|起|至今)", re.I)
_DATE = re.compile(r"(?<!\d)(?:(\d{4})[年./-])?(\d{1,2})[月./-](\d{1,2})(?:日|号)?(?!\d)")


class MarketError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def parse_window(text, today=None):
    """Remove calendar dates before the duration recognizer sees Chinese month/day tokens."""
    today = date.fromisoformat(today) if today else datetime.now(BJ).date()
    fields = {}
    if IPO.search(text):
        fields["period"] = "max"
        text = IPO.sub(" ", text)
    if POST.search(text):
        fields["after_split"] = True
        text = POST.sub(" ", text)

    # A bounded pair of months/years denotes whole calendar months/years.
    def calendar_span(match):
        y1, m1, y2, m2 = match.groups()
        if not (y2 or m2):
            raise MarketError("dates", "截止日期不完整。")
        month1, month2 = int(m1 or 1), int(m2 or 12)
        if not (1 <= month1 <= 12 and 1 <= month2 <= 12):
            raise MarketError("dates", "无效的月份。")
        y2 = y2 or y1
        last = calendar.monthrange(int(y2), month2)[1]
        return f"{y1}-{month1:02d}-01 至 {y2}-{month2:02d}-{last}"

    text = re.sub(
        r"(?<!\d)(\d{4})年(?:(\d{1,2})月)?\s*(?:到|至|和|~|～|—)\s*" r"(?:(\d{4})年)?(?:(\d{1,2})月)?(?![\d年月])",
        calendar_span,
        text,
    )
    matches = [m for m in _DATE.finditer(text) if m[1] or "月" in m[0] or "/" in m[0]]
    if len(matches) > 2:
        raise MarketError("dates", "请只给出一组起止日期。")
    dates = []
    for match in matches:
        year = int(match[1]) if match[1] else (dates[0].year if dates else today.year)
        try:
            value = date(year, int(match[2]), int(match[3]))
            if not match[1] and not dates and value > today:
                value = value.replace(year=year - 1)
            if dates and not match[1] and value < dates[0] and dates[0].month > value.month:
                value = value.replace(year=year + 1)
        except ValueError:
            raise MarketError("dates", "日期无效，请用 YYYY-MM-DD。")
        dates.append(value)
    if dates:
        until = len(dates) == 1 and (
            re.search(r"(?:截至|截止到?|到|至)\s*$", text[: matches[0].start()])
            or re.match(r"\s*(?:之前|以前|为止|截止|前)", text[matches[0].end() :])
        )
        fields["end_date" if until else "start_date"] = dates[0].isoformat()
        if len(dates) == 2:
            fields["end_date"] = dates[1].isoformat()
        for match in reversed(matches):
            text = text[: match.start()] + " " + text[match.end() :]
        text = re.sub(r"(?:从|自|到|截至|至|截止|开始|以后|以後|之后|至今|今天|起|号|日|~|～|—)(?=\s|$|到|至)", " ", text)
    if re.search(r"(?<!\d)(?:19|20)\d{2}(?:年|[./-]\d{1,2})|(?<!\d)\d{8}(?!\d)", text):
        raise MarketError("dates", "请明确起止日，例如 2026-06-01 至 2026-09-30。")
    return text.strip(" ，,。"), fields


def bounds(start_date=None, end_date=None):
    try:
        start, end = [
            date.fromisoformat(s).isoformat() if s is not None else None for s in (start_date, end_date)
        ]
    except (ValueError, TypeError):
        raise MarketError("dates", "请使用有效的 YYYY-MM-DD 日期。")
    if any(orig is not None and orig != clean for orig, clean in ((start_date, start), (end_date, end))):
        raise MarketError("dates", "请使用 YYYY-MM-DD 格式。")
    if start and end and start > end:
        raise MarketError("dates", "开始日期不能晚于结束日期。")
    if (end or start or "") > datetime.now(BJ).date().isoformat():
        raise MarketError("dates", "日期超出已有行情范围。")
    return start, end


def canonical(symbol):
    value = str(symbol or "").strip().upper()
    m = re.fullmatch(r"(?:(?:HK)?(\d{1,5})\.HK|HK(\d{4,5})|(\d{5}))", value)
    if m:
        return f"{int(next(g for g in m.groups() if g)):04d}.HK"
    return value


def check_series(bars, *, macro=False, gaps=True):
    if len(bars) < 2:
        raise MarketError("coverage", "所选区间不足两个有效交易日。")
    last = None
    for b in bars:
        try:
            stamp = date.fromisoformat(b["date"])
            c = float(b["close"])
            o, h, l = (float(b.get(k, c)) for k in ("open", "high", "low"))
            v = float(b.get("volume") or 0)
        except (KeyError, TypeError, ValueError, OverflowError):
            raise MarketError("invalid", "行情缺少有效日期或价格。")
        if (
            not all(math.isfinite(x) for x in (c, o, h, l, v))
            or v < 0
            or (not macro and min(c, o, h, l) <= 0)
            or h < max(o, c, l)
            or l > min(o, c, h)
        ):
            raise MarketError("invalid", "行情价格或成交量异常，已停止制图。")
        if last:
            if stamp <= last[0]:
                raise MarketError("invalid", "交易日重复或顺序异常。")
            if not macro and gaps and not 0.4 < c / last[1] < 2.5:
                raise MarketError("jump", "价格序列存在无法核实的跳变，已停止制图。")
        last = stamp, c


def adjust(bars, splits, reference=None):
    """Use event ratios, never infer a corporate action solely from a large price move."""
    bars = [b.copy() for b in bars]
    check_series(bars, gaps=False)
    state = "verified" if splits else "none"
    boundary = ""
    ref = None
    seen = set()
    for event in sorted(splits, key=lambda e: e["date"]):
        dt, ratio = event["date"], event["ratio"]
        try:
            date.fromisoformat(dt)
        except (ValueError, TypeError):
            raise MarketError("split", "拆股日期无效。")
        if not math.isfinite(ratio) or ratio <= 0 or ratio == 1 or dt in seen:
            raise MarketError("split", "拆股事件比例无效或日期冲突。")
        seen.add(dt)
        if dt > bars[-1]["date"]:
            raise MarketError("split", "拆股事件晚于现有行情，无法核实。")
        if dt <= bars[0]["date"]:
            continue
        idx = next(i for i, b in enumerate(bars) if b["date"] >= dt)
        if bars[idx]["date"] != dt:
            raise MarketError("split", "缺少拆股生效日行情，无法验证复权。")

        # Compare the overnight price ratio in both units. A shifted provider boundary
        # needs independent raw-close evidence on both sides and on the effective date.
        def gap(i):
            return float(bars[i].get("open", bars[i]["close"])) / bars[i - 1]["close"]

        slack = min(math.log(1.55), abs(math.log(ratio)) * 0.44)
        cut = None
        if abs(math.log(gap(idx) * ratio)) <= slack:
            cut = idx
        elif abs(math.log(gap(idx))) > max(slack, 0.025):
            raise MarketError("split", "拆股日前后价格与事件比例不符。")
        if cut is None and (ratio >= 1.8 or ratio <= 0.55):
            candidates = [
                i
                for i in range(max(1, idx - 20), idx)
                if abs(math.log(gap(i) * ratio)) < slack and not 0.55 < gap(i) < 1.8
            ]
            if candidates:
                if len(candidates) != 1 or not reference:
                    raise MarketError("split", "拆股折算分界不明确，无法核验。")
                cut = candidates[0]
                if ref is None:
                    ref = reference()
                for j in range(cut - 1, idx + 1):
                    bar = bars[j]
                    scale = ratio if cut <= j < idx else 1
                    if not math.isclose(ref.get(bar["date"], 0), bar["close"] * scale, rel_tol=0.005):
                        raise MarketError("split", "拆股折算分界与独立原始日线不符。")
                boundary = bars[cut]["date"]
                state = "repaired"
        if cut is not None:
            for b in bars[:cut]:
                for k in ("open", "high", "low", "close"):
                    if k in b:
                        b[k] /= ratio
                b["volume"] = b.get("volume", 0) * ratio
            if state != "repaired":
                state = "adjusted"
    check_series(bars)
    return dict(bars=bars, adjustment=state, boundary=boundary, splits=splits)


def yahoo_series(symbol, result, reference=None):
    meta = result["meta"]
    if canonical(meta.get("symbol")) != canonical(symbol):
        raise MarketError("symbol", "行情返回的股票代码与请求不符。")
    if meta.get("dataGranularity", "1d") != "1d":
        raise MarketError("coverage", "接口没有返回所需日线。")
    try:
        tz = ZoneInfo(meta.get("exchangeTimezoneName") or "UTC")
    except ZoneInfoNotFoundError:
        tz = timezone(timedelta(seconds=int(meta.get("gmtoffset") or 0)))

    def day(ts):
        return datetime.fromtimestamp(ts, tz).date().isoformat()

    q = result["indicators"]["quote"][0]
    bars = []
    for i, ts in enumerate(result["timestamp"]):
        if q["close"][i] is None:
            if any(i < len(q.get(k, [])) and q[k][i] is not None for k in ("open", "high", "low")):
                raise MarketError("invalid", "日线收盘价格缺失。")
            continue
        if any(i >= len(q.get(k, [])) or q[k][i] is None for k in ("open", "high", "low")):
            raise MarketError("invalid", "日线缺少开盘、最高或最低价格。")
        bar = dict(date=day(ts), ts=ts)
        for key in ("open", "high", "low", "close", "volume"):
            v = q.get(key, [])
            x = v[i] if len(v) > i else None
            bar[key] = float(x if x is not None else (0 if key == "volume" else q["close"][i]))
        bars.append(bar)
    events = []
    for s in ((result.get("events") or {}).get("splits") or {}).values():
        if not float(s["denominator"]):
            raise MarketError("split", "拆股比例无效。")
        events.append(dict(date=day(s["date"]), ratio=float(s["numerator"]) / float(s["denominator"])))
    first = meta.get("firstTradeDate")
    return dict(
        symbol=canonical(symbol),
        name=meta.get("shortName") or meta.get("longName") or symbol,
        currency=meta.get("currency", ""),
        source="Yahoo Finance",
        instrument=meta.get("instrumentType", ""),
        exchange=meta.get("exchangeName", ""),
        exchange_label=meta.get("fullExchangeName") or meta.get("exchangeName", ""),
        market_offset=int(meta.get("gmtoffset") or 0),
        latest_day=bars[-1]["date"] if bars else "",
        listing=day(first) if first is not None else "",
        **adjust(bars, events, reference),
    )


def select_range(series, start=None, end=None, after_split=False, ipo=False):
    bars = series["bars"]
    if after_split:
        events = [e for e in series.get("splits", []) if e["date"] <= (end or bars[-1]["date"])]
        if not events:
            raise MarketError("split_missing", "未查到可核实的拆股事件，请指定起始日期。")
        event = max(events, key=lambda e: e["date"])
        series["split_date"] = event["date"]
        start = max(start or "", event["date"])
        if start == event["date"] and not any(b["date"] == start for b in bars):
            raise MarketError("coverage", "缺少拆股生效日行情，不能从其他日期代替。")
    if ipo and not start and not after_split:
        first = series.get("listing")
        if not first or bars[0]["date"] != first:
            raise MarketError("coverage", "无法核实上市首日或首日行情缺失。")
    selected = [b for b in bars if (not start or b["date"] >= start) and (not end or b["date"] <= end)]
    check_series(selected, macro=series.get("is_macro", False))
    if not series.get("is_macro"):
        if start and (date.fromisoformat(selected[0]["date"]) - date.fromisoformat(start)).days > 10:
            raise MarketError("coverage", "起始日附近缺少交易数据，请核对日期与上市时间。")
        if end and (date.fromisoformat(end) - date.fromisoformat(selected[-1]["date"])).days > 10:
            raise MarketError("coverage", "截止日附近缺少交易数据。")
    series["bars"] = selected
    return series

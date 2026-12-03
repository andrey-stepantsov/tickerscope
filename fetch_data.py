#!/usr/bin/env python3
"""
Fetch real price history into data.json via Yahoo Finance v8 API (stdlib only).

Yahoo Finance caps unscoped daily history. This script requests an explicit
period instead: daily bars for the last 365 days, weekly bars from 1990.

Weekly bars are stamped on different weekdays depending on the symbol.
^DJI is Wednesday 00:00 America/New_York for a long history request. Equities,
^GSPC, and ^NDX are Monday, plus a last bar stamped "now" for the in-progress
week. The master calendar is the Monday of each bar's week, so every symbol
shares one ~52-bar year. Closes still forward-fill onto weeks a symbol did
not trade; open/high/low stay empty on those weeks.

Usage:
    python3 fetch_data.py
    python3 fetch_data.py --self-test
"""
import json, sys, datetime, time
import urllib.request, urllib.parse, urllib.error
from collections import Counter
from zoneinfo import ZoneInfo

# Equities only. S&P 500, the Dow, and the Nasdaq-100 stay in BENCHES.
# ANT (Anthropic, PBC) first traded on Nasdaq on 2026-11-19, so its
# printed history is a couple of weeks. Leading empty closes are expected.
COMPANIES = {
    "NVDA": "NVDA",
    "AMD": "AMD",
    "MU": "MU",
    "TSM": "TSM",
    "AVGO": "AVGO",
    "GOOGL": "GOOGL",
    "ANT": "ANT",
}
BENCHES = {"SPX": "^GSPC", "DJIA": "^DJI", "NDX": "^NDX"}
LABELS = {**COMPANIES, **BENCHES}

HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"}
NY = ZoneInfo("America/New_York")
UTC = datetime.timezone.utc

# A full year of Mondays is 52 or 53. Anything near 104 is the old doubled calendar.
WEEKLY_BARS_PER_FULL_YEAR = range(48, 57)
# Last 52 weekly points are the 1Y window; the span is 51 weeks when spacing is 7 days.
WEEKLY_52_SPAN = (340, 380)
WEEKLY_156_SPAN = (1000, 1160)


def utc_midnight(date_str):
    return int(datetime.datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=UTC).timestamp())


def bar_day(ts):
    """Exchange calendar date. Daily stamps are 09:30 ET; weekly stamps are midnight ET."""
    return datetime.datetime.fromtimestamp(ts, NY).date()


def week_monday(day):
    return day - datetime.timedelta(days=day.weekday())


def _round_bar(o, h, l, c):
    return {
        "o": round(float(o), 4), "h": round(float(h), 4),
        "l": round(float(l), 4), "c": round(float(c), 4),
    }


def fetch(sym, interval, start_date, end_date=None):
    """
    Fetch OHLC from the Yahoo v8 chart API.
    Returns {YYYY-MM-DD: {o,h,l,c}} keyed by the America/New_York calendar date.
    Two observations on the same date keep the first open and the later close.
    """
    start_ts = utc_midnight(start_date)
    if end_date:
        end_ts = utc_midnight(end_date) + 86400
    else:
        end_ts = int(datetime.datetime.now(UTC).timestamp()) + 86400

    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
           f"?interval={interval}&period1={start_ts}&period2={end_ts}")

    req = urllib.request.Request(url, headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}") from e

    result = d.get("chart", {}).get("result")
    if not result:
        err = d.get("chart", {}).get("error", {})
        raise RuntimeError(f"empty result: {err}")

    result = result[0]
    tss    = result.get("timestamp") or []
    quotes = result["indicators"]["quote"][0]
    opens  = quotes.get("open",  [])
    highs  = quotes.get("high",  [])
    lows   = quotes.get("low",   [])
    closes = quotes.get("close", [])

    ordered = []
    for i, ts in enumerate(tss):
        try:
            o, h, l, c = opens[i], highs[i], lows[i], closes[i]
            if None in (o, h, l, c):
                continue
            ordered.append((int(ts), _round_bar(o, h, l, c)))
        except (TypeError, ValueError, IndexError):
            continue
    ordered.sort(key=lambda item: item[0])

    out = {}
    for ts, bar in ordered:
        key = bar_day(ts).isoformat()
        prev = out.get(key)
        if prev is None:
            out[key] = bar
        else:
            # Same session reported twice (official bar, then a live quote).
            out[key] = _round_bar(prev["o"], max(prev["h"], bar["h"]), min(prev["l"], bar["l"]), bar["c"])
    return out


def to_weekly_calendar(series):
    """
    Collapse bars onto the Monday of their week.

    ^DJI's Wednesday bar and everyone else's Monday bar are the same week.
    ^NDX matches ^GSPC: Monday stamps, plus a "now" bar inside the open week.
    That mid-week bar updates the week's close and range and must not become
    a second point. A stamp on any other weekday in the week folds the same way.
    """
    buckets = {}
    for date_str, bar in series.items():
        monday = week_monday(datetime.date.fromisoformat(date_str)).isoformat()
        buckets.setdefault(monday, []).append((date_str, bar))
    out = {}
    for monday, bars in buckets.items():
        bars.sort(key=lambda item: item[0])
        if len(bars) == 1:
            out[monday] = bars[0][1]
            continue
        first, last = bars[0][1], bars[-1][1]
        out[monday] = _round_bar(
            first["o"],
            max(b["h"] for _, b in bars),
            min(b["l"] for _, b in bars),
            last["c"],
        )
    return out


def align_series(raw):
    """
    Share one date index across symbols.
    Close is forward-filled after a symbol's first real print.
    Open/high/low stay null where that symbol has no bar, so candles
    are not invented.
    """
    if not raw:
        return None
    lo = min(min(s) for s in raw.values())
    hi = min(max(s) for s in raw.values())
    master = sorted({d for s in raw.values() for d in s if lo <= d <= hi})

    def aligned(s):
        o, h, l, c, last_c = [], [], [], [], None
        for d in master:
            if d in s:
                bar = s[d]
                last_c = bar["c"]
                o.append(bar["o"]); h.append(bar["h"]); l.append(bar["l"]); c.append(last_c)
            else:
                o.append(None); h.append(None); l.append(None)
                c.append(last_c)
        return {"o": o, "h": h, "l": l, "c": c}

    series, ohlc, benches, bench_ohlc = {}, {}, {}, {}
    for lbl, s in raw.items():
        a = aligned(s)
        if lbl in COMPANIES:
            series[lbl] = a["c"]; ohlc[lbl] = a
        elif lbl in BENCHES:
            benches[lbl] = a["c"]; bench_ohlc[lbl] = a
    if not master:
        return None
    return {
        "dates": master, "start": master[0], "end": master[-1],
        "series": series, "ohlc": ohlc,
        "benches": benches, "benchOhlc": bench_ohlc,
    }


def build_dataset(interval, start_date, label):
    """Fetch every symbol. Missing symbols are left absent for sanity_check."""
    raw = {}
    for lbl, sym in LABELS.items():
        for attempt in range(3):
            try:
                s = fetch(sym, interval, start_date)
                if interval == "1wk":
                    s = to_weekly_calendar(s)
                # Two bars is the floor. A new listing (~2 weeks) is much
                # shorter than a year and must still be published.
                if len(s) < 2:
                    print(f"  ! {lbl} ({sym}): too few rows ({len(s)})")
                    break
                raw[lbl] = s
                print(f"  ok {lbl:<6} {sym:<8} {len(s):4} {label} bars  "
                      f"({min(s)} → {max(s)})")
                break
            except Exception as e:
                if attempt < 2:
                    time.sleep(2)
                else:
                    print(f"  ! {lbl} ({sym}): {e}")
    return align_series(raw)


def _dates(ds):
    return [datetime.date.fromisoformat(d) for d in ds["dates"]]


def sanity_check(ds, interval, now=None):
    """
    Return a list of problems. Empty means the dataset is safe to publish.
    `now` turns on a recency check; self-test fixtures omit it.
    """
    errors = []
    if not ds or not ds.get("dates") or len(ds["dates"]) < 2:
        return ["no dataset"]
    dates = ds["dates"]
    dts = _dates(ds)
    if dates != sorted(set(dates)):
        errors.append("dates are not a unique sorted calendar")
    if any(d.weekday() != 0 for d in dts) and interval == "1wk":
        errors.append("weekly calendar has a bar that is not a Monday")

    for lbl in list(COMPANIES) + list(BENCHES):
        bucket = ds["series"] if lbl in COMPANIES else ds["benches"]
        ohlc = ds["ohlc"] if lbl in COMPANIES else ds["benchOhlc"]
        if lbl not in bucket:
            errors.append(f"missing symbol {lbl}")
            continue
        closes = bucket[lbl]
        if len(closes) != len(dates):
            errors.append(f"{lbl} length {len(closes)} != {len(dates)} dates")
            continue
        valid = [v for v in closes if v is not None]
        # A name may list mid-history (ANT, first trade 2026-11-19).
        # Closes before that print stay empty. Two real closes are enough;
        # the span checks below are on the shared calendar, not each symbol.
        if len(valid) < 2:
            errors.append(f"{lbl} has {len(valid)} closes")
        if any(v is not None and (not isinstance(v, (int, float)) or v <= 0) for v in closes):
            errors.append(f"{lbl} has a non-positive close")
        bars = ohlc.get(lbl)
        if not bars:
            errors.append(f"{lbl} has no OHLC")
            continue
        inverted = 0
        for i in range(len(dates)):
            o, h, l, c = bars["o"][i], bars["h"][i], bars["l"][i], bars["c"][i]
            if None in (o, h, l):
                continue
            if h + 1e-6 < max(o, l, c) or l - 1e-6 > min(o, h, c):
                inverted += 1
        if inverted > 5:
            errors.append(f"{lbl} has {inverted} inverted OHLC bars")

    gaps = [(dts[i] - dts[i - 1]).days for i in range(1, len(dts))]
    span = max((dts[-1] - dts[0]).days, 1)
    if interval == "1wk":
        ratio = len(dts) / (span / 7)
        if not 0.90 <= ratio <= 1.10:
            errors.append(
                f"weekly density {len(dts)} bars / {span} days "
                f"(ratio {ratio:.2f} vs one bar per week)"
            )
        odd = [g for g in gaps if g not in (7, 14)]
        if len(odd) > 2 or any(g > 21 for g in gaps):
            errors.append(f"weekly gaps look wrong (max {max(gaps)}, {len(odd)} not 7 or 14 days)")
        by_year = Counter(d.year for d in dts)
        for year, n in sorted(by_year.items()):
            days = [d for d in dts if d.year == year]
            full = days[0].month == 1 and days[0].day <= 7 and days[-1].month == 12 and days[-1].day >= 24
            if full and n not in WEEKLY_BARS_PER_FULL_YEAR:
                errors.append(f"{year} has {n} weekly bars, expected ~52")
        if len(dts) >= 52:
            span52 = (dts[-1] - dts[-52]).days
            lo, hi = WEEKLY_52_SPAN
            if not lo <= span52 <= hi:
                errors.append(f"last 52 weekly bars span {span52} days, expected about a year")
        if len(dts) >= 156:
            span156 = (dts[-1] - dts[-156]).days
            lo, hi = WEEKLY_156_SPAN
            if not lo <= span156 <= hi:
                errors.append(f"last 156 weekly bars span {span156} days, expected about 3 years")
        if now is not None and (now - dts[-1]).days > 12:
            errors.append(f"weekly series ends {dts[-1].isoformat()}, {(now - dts[-1]).days} days ago")
    elif interval == "1d":
        if len(dts) < 200:
            errors.append(f"daily bars {len(dts)} < 200 (expected ~250 over the last year)")
        ratio = len(dts) / span
        if ratio < 0.55 or ratio > 0.85:
            errors.append(f"daily density {len(dts)} bars / {span} days (ratio {ratio:.2f})")
        if gaps and max(gaps) > 10:
            errors.append(f"daily gap of {max(gaps)} days")
        if now is not None and (now - dts[-1]).days > 6:
            errors.append(f"daily series ends {dts[-1].isoformat()}, {(now - dts[-1]).days} days ago")
    return errors


def _fixture_bar(px):
    return {"o": px, "h": px + 1, "l": px - 1, "c": px}


def _mondays(start, weeks, px0):
    day = week_monday(datetime.date.fromisoformat(start))
    return {
        (day + datetime.timedelta(days=7 * i)).isoformat(): _fixture_bar(px0 + i)
        for i in range(weeks)
    }


def _weekdays(start, n, px0):
    day = datetime.date.fromisoformat(start)
    out = {}
    while len(out) < n:
        if day.weekday() < 5:
            out[day.isoformat()] = _fixture_bar(px0 + len(out))
        day += datetime.timedelta(days=1)
    return out


def self_test():
    """Offline checks for the week calendar and the sanity gate. No network."""
    # Wednesday index bars + Monday equity bars + a live "now" quote in the last week.
    weeks = 60
    monday = _mondays("2024-01-01", weeks, 100)
    wednesday = {}
    for date_str, bar in monday.items():
        wed = datetime.date.fromisoformat(date_str) + datetime.timedelta(days=2)
        wednesday[wed.isoformat()] = _fixture_bar(bar["c"] + 50)
    last_monday = max(monday)
    now = (datetime.date.fromisoformat(last_monday) + datetime.timedelta(days=2)).isoformat()
    monday[now] = {"o": 50, "h": 400, "l": 40, "c": 180}  # must not replace the week's open

    folded = to_weekly_calendar(dict(monday))
    raw = {lbl: dict(folded) for lbl in COMPANIES}
    raw["SPX"] = dict(folded)
    raw["DJIA"] = to_weekly_calendar(wednesday)
    # ^NDX is Monday like ^GSPC, plus one mid-week "now" quote. Folding must
    # keep the Monday open, take the later close, and share SPX's Mondays.
    # A Friday stamp (any other weekday) lands on that same Monday.
    ndx_mondays = _mondays("2024-01-01", weeks, 300)
    ndx_stamped = dict(ndx_mondays)
    ndx_stamped[now] = {"o": 10, "h": 900, "l": 5, "c": 777}
    ndx_folded = to_weekly_calendar(ndx_stamped)
    assert set(ndx_folded) == set(folded)
    assert len(ndx_folded) == weeks
    assert all(datetime.date.fromisoformat(d).weekday() == 0 for d in ndx_folded)
    assert ndx_folded[last_monday]["o"] == 300 + weeks - 1
    assert ndx_folded[last_monday]["c"] == 777
    assert ndx_folded[last_monday]["h"] == 900
    assert ndx_folded[last_monday]["l"] == 5
    friday = {}
    for date_str, bar in ndx_mondays.items():
        fri = datetime.date.fromisoformat(date_str) + datetime.timedelta(days=4)
        friday[fri.isoformat()] = bar
    assert set(to_weekly_calendar(friday)) == set(ndx_mondays)
    raw["NDX"] = ndx_folded
    # ANT lists ~2 weeks before the end of the sample: two Monday bars.
    # That must align with leading empty closes and still pass the gate.
    last_two = sorted(folded)[-2:]
    raw["ANT"] = {d: folded[d] for d in last_two}
    ds = align_series(raw)
    assert ds, "fixture did not align"
    assert all(datetime.date.fromisoformat(d).weekday() == 0 for d in ds["dates"])
    assert len(ds["dates"]) == weeks, len(ds["dates"])
    # Same-week quote kept the Monday open and took the later close / wider range.
    assert ds["ohlc"]["NVDA"]["o"][-1] == 100 + weeks - 1
    assert ds["ohlc"]["NVDA"]["c"][-1] == 180
    assert ds["ohlc"]["NVDA"]["h"][-1] == 400
    assert ds["ohlc"]["NVDA"]["l"][-1] == 40
    # DJIA Wednesday landed on the equity Monday, with a real candle (not a null).
    assert ds["benchOhlc"]["DJIA"]["o"][0] is not None
    assert ds["benches"]["DJIA"][0] is not None
    # NDX's mid-week quote joined the last Monday and did not add a date.
    assert len(ds["benches"]["NDX"]) == len(ds["dates"]) == weeks
    assert ds["benches"]["NDX"][-1] == 777
    assert ds["benchOhlc"]["NDX"]["o"][-1] == 300 + weeks - 1
    assert ds["benchOhlc"]["NDX"]["c"][-1] == 777
    assert ds["dates"] == sorted(ndx_folded)
    null_ohlc = sum(1 for v in ds["ohlc"]["NVDA"]["o"] if v is None)
    assert null_ohlc == 0
    # Short listing: empty closes until the first print, then values. No fill before that.
    ant = ds["series"]["ANT"]
    first = next(i for i, v in enumerate(ant) if v is not None)
    assert first == weeks - 2, first
    assert all(v is None for v in ant[:first])
    assert all(v is not None for v in ant[first:])
    assert ds["ohlc"]["ANT"]["o"][first - 1] is None
    assert ds["ohlc"]["ANT"]["o"][first] is not None
    assert sum(v is not None for v in ant) == 2

    # Doubled Mon/Wed calendar must be rejected. This is the old union, before week folding.
    monday_only = {d: b for d, b in monday.items() if datetime.date.fromisoformat(d).weekday() == 0}
    doubled_raw = {k: (wednesday if k == "DJIA" else dict(monday_only)) for k in list(COMPANIES) + list(BENCHES)}
    bad = align_series(doubled_raw)
    bad_errors = sanity_check(bad, "1wk")
    assert any("weekly" in e or "Monday" in e or "bars" in e for e in bad_errors), bad_errors

    good_errors = sanity_check(ds, "1wk")
    # Fixture is only 60 weeks, so the 3Y span check does not apply; 1Y span should pass.
    # ANT's two closes are part of this fixture, so a complaint about them fails the test.
    assert good_errors == [], good_errors

    # Absurd hole.
    gappy = align_series({k: {d: b for d, b in raw[k].items()
                              if d < "2024-03-01" or d > "2024-06-01"} for k in raw})
    gap_errors = sanity_check(gappy, "1wk")
    assert any("gap" in e or "density" in e for e in gap_errors), gap_errors

    # Missing symbol.
    dropped = align_series({k: v for k, v in raw.items() if k != "NVDA"})
    miss = sanity_check(dropped, "1wk")
    assert any("missing symbol NVDA" in e for e in miss), miss

    # Daily calendar of ~2 years of weekdays, with ANT present for only the
    # last 10 sessions (~2 weeks). The shared calendar still has to look like
    # a full daily history; the short name must not fail the gate.
    sessions = _weekdays("2024-01-02", 230, 50)
    daily_raw = {lbl: dict(sessions) for lbl in list(COMPANIES) + list(BENCHES)}
    tail = sorted(sessions)[-10:]
    daily_raw["ANT"] = {d: sessions[d] for d in tail}
    daily = align_series(daily_raw)
    assert daily, "daily fixture did not align"
    ant_d = daily["series"]["ANT"]
    d_first = next(i for i, v in enumerate(ant_d) if v is not None)
    assert d_first > 0 and all(v is None for v in ant_d[:d_first])
    assert sum(v is not None for v in ant_d) == 10
    daily_errors = sanity_check(daily, "1d")
    assert daily_errors == [], daily_errors

    # A single close is still too thin to publish.
    one = dict(daily_raw)
    last = max(sessions)
    one["ANT"] = {last: sessions[last]}
    one_errors = sanity_check(align_series(one), "1d")
    assert any("ANT" in e and "close" in e for e in one_errors), one_errors

    print("self-test ok")


def main():
    today = datetime.datetime.now(NY).date()
    daily_start  = (today - datetime.timedelta(days=365)).isoformat()
    weekly_start = "1990-01-01"

    print(f"Fetching weekly (from {weekly_start})…")
    weekly = build_dataset("1wk", weekly_start, "weekly")
    weekly_errors = sanity_check(weekly, "1wk", now=today)
    if weekly_errors:
        print("\nWeekly data failed sanity checks; not writing data.json.")
        for err in weekly_errors:
            print(f"  ! {err}")
        sys.exit(1)

    print(f"\nFetching daily (from {daily_start})…")
    daily = build_dataset("1d", daily_start, "daily")
    daily_errors = sanity_check(daily, "1d", now=today)
    if daily_errors:
        print("\nDaily data failed; short horizons will use weekly bars.")
        for err in daily_errors:
            print(f"  ! {err}")
        daily = None

    data = {
        "meta": {
            "source": "finance.yahoo.com",
            "interval": "dual",
            "generated": datetime.datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "start": weekly["start"], "end": weekly["end"], "ohlc": True,
        },
        "dates":     weekly["dates"],
        "series":    weekly["series"],
        "ohlc":      weekly["ohlc"],
        "benches":   weekly["benches"],
        "benchOhlc": weekly["benchOhlc"],
        "weekly": {k: weekly[k] for k in ("dates", "series", "ohlc", "benches", "benchOhlc")},
        "daily":  ({k: daily[k] for k in ("dates", "series", "ohlc", "benches", "benchOhlc")}
                   if daily else None),
    }

    with open("data.json", "w") as f:
        json.dump(data, f, separators=(",", ":"))

    def span(dates, n):
        a = datetime.date.fromisoformat(dates[-n])
        b = datetime.date.fromisoformat(dates[-1])
        return (b - a).days

    w_dates = weekly["dates"]
    print(f"\nWrote data.json"
          f"\n  weekly: {len(w_dates)} Monday bars  {weekly['start']} → {weekly['end']}"
          f"\n  last 52 bars span {span(w_dates, 52)} days; last 156 span {span(w_dates, 156)} days")
    if daily:
        print(f"  daily:  {len(daily['dates'])} bars  {daily['start']} → {daily['end']}")
    else:
        print("  daily:  omitted")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        main()

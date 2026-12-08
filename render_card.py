#!/usr/bin/env python3
"""Draw AI Market Pull share cards and the stub pages that carry them.

Static Pages cannot paint a different image per query string, and X reads
Open Graph tags from the HTML it fetches, ignoring the query, and caches
that card by the page URL. This script renders twelve latest cards — 1M,
3M, 6M, 1Y, 3Y, 10Y, each combined and individual — plus the same twelve
for every trading day in the last 30 calendar days. Each stub carries that
window's image and headline, then sends people to the chart. Dated stubs
live at /s/<YYYY-MM-DD>/<range>-<agg>/ and pass asof. The undated stubs stay
at /s/<range>-<agg>/ and always show the latest bar.

The dated pages that deploy keeps are frozen on the orphan `cards` branch
by cards_archive.py: a (date, range, agg) card is drawn once, then left
alone. This script can still bake a local preview of that window into
`_site/` without committing it. 404.html carries a neutral card with no
figures for any path that has no stub. A date in the last 3 years with no
frozen card gets a real stub from cards_archive.py instead, so that URL
returns HTTP 200.

The combined card is the page's combined chart: the equal-weight AI stack
(solid gold) against the equal-weight S&P 500, Dow, and Nasdaq-100 (dashed),
indexed to 100. A stock counts in that average only when it has a close at
or before the window's first bar. A later listing is left out of the line,
the headline, and the alt text, and the card says so. The individual card
draws every stock and every benchmark, and marks a listing's first point.
Both headlines are the page's pull line, the two combined numbers over that
horizon, not a single-stock leader. An as-of date ends the window on the
last trading bar on or before that date, the same slice the page uses.

The price fetcher stays stdlib-only. A PNG needs a rasterizer, and Pillow is
the small option: one wheel with libpng and FreeType. When pngquant is on
PATH the stored file is a palette PNG (quality 70–95). Otherwise Pillow
quantizes to 256 colors. The card stays 1200×628 either way.

Usage:
    python3 render_card.py --self-test
    python3 render_card.py --data data.json --site _site
    python3 cards_archive.py self-test
    python3 cards_archive.py publish --data data.json --site _site
"""
import argparse
import datetime
import hashlib
import html
import io
import json
import math
import re
import shutil
import subprocess
import sys
import tempfile
import time
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

SITE = "https://andrey-stepantsov.github.io/tickerscope"
W, H = 1200, 628
SCALE = 3  # draw large, downsample for smooth lines and type

RANGES = ("1M", "3M", "6M", "1Y", "3Y", "10Y")
AGGS = ("combined", "individual")
DEFAULT_RANGE = "3M"
DEFAULT_AGG = "combined"
# Catch-up window for cards_archive.py. A deploy draws any (date, range, agg)
# in this many calendar days that the cards branch does not already have.
# The first run therefore seeds the trading days the 30-day build used to
# publish. Cards already on the branch are not drawn again.
HISTORY_DAYS = 30
# How long a frozen PNG stays. The page's CARD_RETENTION_DAYS matches this.
# 1096 days is three years plus a day, so a leap day does not age out early.
# Prune compares calendar years as well, via cards_archive.retention_cutoff.
RETENTION_DAYS = 1096
RANGE_MONTHS = {"1M": 1, "3M": 3, "6M": 6, "1Y": 12, "3Y": 36, "10Y": 120}
DAILY_RANGES = {"1M", "3M", "6M"}

BG = (13, 15, 20)
PANEL = (19, 22, 29)
INK = (233, 228, 216)
DIM = (154, 160, 173)
FAINT = (91, 97, 112)
LINE = (39, 44, 56)
GRID = (29, 33, 43)
GOLD = (232, 184, 75)
GREEN = (95, 208, 160)
RED = (228, 104, 95)

# Same order and colors as UNIVERSE / BENCHES / COMPOSITE in index.html.
COMPANIES = [
    ("NVDA", (0x8F, 0xD1, 0x4F)),
    ("AMD", (0xE4, 0x68, 0x5F)),
    ("MU", (0x6A, 0xA6, 0xF0)),
    ("TSM", (0x3D, 0xCF, 0xC4)),
    ("AVGO", (0xC9, 0x8C, 0xE0)),
    ("GOOGL", (0xF0, 0xA0, 0x5A)),
    ("ANT", (0xF4, 0x72, 0xB6)),
]
BENCHES = [
    ("SPX", "S&P 500", (0xF4, 0xEE, 0xE0), (8, 6)),
    ("DJIA", "Dow", (0xAE, 0xB6, 0xC6), (2, 6)),
    ("NDX", "Nasdaq-100", (0x9D, 0xC4, 0xF5), (12, 5)),
]
# Page COMPOSITE: CMP solid gold, BMK dashed "8 6".
CMP_COLOR = GOLD
CMP_WIDTH = 3.4
BMK_COLOR = (0xAE, 0xB6, 0xC6)
BMK_DASH = (8, 6)
BMK_WIDTH = 2.7

MINUS = "\u2212"  # fmtTenths
EM = "\u2014"  # fmtTenths null
MID = "\u00b7"
TAGLINE = "How hard the AI stack is pulling the market"
BRAND = "AI MARKET PULL"
BRAND_TRACKING = 3.2
MARGIN = 48

FONT_DIR = Path(__file__).resolve().parent / "assets" / "fonts"
FONTS = {
    "sans": "IBMPlexSans-Regular.ttf",
    "sans-semibold": "IBMPlexSans-SemiBold.ttf",
    "mono": "IBMPlexMono-Medium.ttf",
    "display": "Fraunces-Black.ttf",
    "italic": "Fraunces-SemiBoldItalic.ttf",
}

# Tags whose content render_card.py replaces in the published root HTML.
STAMPED = (
    ("property", "og:title"),
    ("property", "og:description"),
    ("property", "og:image"),
    ("property", "og:image:secure_url"),
    ("property", "og:image:alt"),
    ("name", "description"),
    ("name", "twitter:title"),
    ("name", "twitter:description"),
    ("name", "twitter:image"),
    ("name", "twitter:image:alt"),
)


def px(n):
    return int(round(n * SCALE))


@lru_cache(maxsize=None)
def font(kind, css_px):
    path = FONT_DIR / FONTS[kind]
    if not path.is_file():
        sys.exit(f"missing font {path}")
    return ImageFont.truetype(str(path), max(1, px(css_px)))


def text_width(fnt, s):
    return fnt.getlength(s) / SCALE


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def js_round(n):
    """Math.round for the positive window sizes the page uses."""
    return int(math.floor(float(n) + 0.5))


def window_points(range_key, daily):
    """Same bar count as windowPointCount: max(2, round(months * perMonth))."""
    months = RANGE_MONTHS[range_key]
    per = 21.0 if daily else 4.33
    return max(2, js_round(months * per))


def fmt_pct(pct):
    """Signed one-decimal percent, matching JS (chg>=0?'+':'')+chg.toFixed(1)."""
    if pct is None or not is_num(pct):
        return None
    expanded = Decimal(format(float(pct), ".15f"))
    rounded = expanded.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    body = format(abs(rounded), ".1f")
    if pct < 0 and body == "0.0":
        return "-0.0%"
    if pct >= 0:
        return "+" + body + "%"
    return "-" + body + "%"


def tenths(n):
    """Integer tenths, matching the page: Number(Math.abs(n).toFixed(1)).

    Negative zero is kept, so a rounded -0.04 stays −0.0% and subtracts as -0.
    """
    text = fmt_pct(n)
    if text is None:
        return None
    neg = text.startswith("-")
    body = text[1:-1]
    value = int(body.replace(".", ""))
    if value == 0:
        return -0.0 if neg else 0.0
    return -float(value) if neg else float(value)


def _neg_tenths(t):
    return t < 0 or math.copysign(1.0, t) < 0


def fmt_tenths(t, suffix):
    """Page fmtTenths. suffix is '%', or ' pts' with the leading space."""
    if t is None:
        return EM
    neg = _neg_tenths(t)
    abs_i = abs(int(t))
    sign = MINUS if neg else "+"
    return f"{sign}{abs_i // 10}.{abs_i % 10}{suffix}"


def pull_sentence(stack, indexes, spread, range_key):
    """The live headline: pullSentence in index.html."""
    sentence = (
        f"AI stack {fmt_tenths(stack, '%')} vs indexes {fmt_tenths(indexes, '%')} "
        f"over {range_key}"
    )
    if spread is not None:
        sentence += f" {MID} spread {fmt_tenths(spread, ' pts')}"
    return sentence


def pct_change(values):
    """Same window return as the page: last finite / first non-zero finite."""
    first = None
    for v in values:
        if is_num(v) and v != 0:
            first = float(v)
            break
    last = None
    for v in reversed(values):
        if is_num(v):
            last = float(v)
            break
    if first is None or last is None:
        return None
    return (last / first - 1.0) * 100.0


def first_finite(values):
    """firstFinite: first finite non-zero, the rebase point of a series."""
    if not isinstance(values, list):
        return None
    for v in values:
        if is_num(v) and v != 0:
            return float(v)
    return None


def covers_window(values):
    """Close on the window's first bar. Same rule as coversWindow.

    Closes forward-fill after the first print, so a number here is a real
    close at or before that bar. A later listing is null and stays out.
    """
    if not isinstance(values, list) or not values:
        return False
    v = values[0]
    return is_num(v) and v != 0


def first_valid_index(values):
    if not isinstance(values, list):
        return None
    for i, v in enumerate(values):
        if is_num(v) and v != 0:
            return i
    return None


def first_valid_date(series, dates):
    idx = first_valid_index(series)
    if idx is None or not dates or idx >= len(dates):
        return None
    return dates[idx]


def _iso_day(iso):
    try:
        day = datetime.date.fromisoformat(str(iso)[:10])
    except ValueError:
        return None
    return day


def same_listing_week(daily_iso, weekly_iso):
    """Weekly bars are Monday. A listing later that week is 0 to 6 days on."""
    daily = _iso_day(daily_iso)
    weekly = _iso_day(weekly_iso)
    if daily is None or weekly is None:
        return False
    diff = (daily - weekly).days
    return 0 <= diff <= 6


def prefer_listing(daily_iso, weekly_iso, on_screen):
    if daily_iso and weekly_iso and same_listing_week(daily_iso, weekly_iso):
        return daily_iso
    return on_screen


def _pack_listing(pack, tk):
    if not isinstance(pack, dict):
        return None
    return first_valid_date(pack.get("series", {}).get(tk), pack.get("dates"))


def listing_iso(data, tk, series, dates):
    """First session to name in the note. Monday stamps defer to that week's daily bar."""
    on_screen = first_valid_date(series, dates)
    if not isinstance(data, dict):
        return on_screen
    daily = _pack_listing(data.get("daily"), tk)
    weekly = _pack_listing(data.get("weekly"), tk)
    return prefer_listing(daily, weekly, on_screen)


def fmt_month_day(iso, with_year):
    day = _iso_day(iso)
    if day is None:
        return str(iso or "")
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    label = f"{months[day.month - 1]} {day.day}"
    if with_year:
        label += f", {day.year}"
    return label


def coverage_notes(tickers, companies, dates, range_key, data=None):
    """Same sentence as coverageNotes on the page."""
    parts = []
    companies = companies or {}
    for tk in tickers:
        series = companies.get(tk)
        if covers_window(series):
            continue
        when = listing_iso(data, tk, series, dates) if data is not None else first_valid_date(series, dates)
        if when:
            parts.append(f"{tk} not in the {range_key} average: listed {fmt_month_day(when, True)}")
        else:
            parts.append(f"{tk} not in the {range_key} average: no close in this window")
    return " ".join(parts)


def count_covering(tickers, companies):
    companies = companies or {}
    return sum(1 for tk in tickers if covers_window(companies.get(tk)))


def composite_index(arrays):
    """Equal-weight of each series indexed to its own first valid close.

    Same loop as compositeIndex on the page. A name counts only when its
    first bar is already a close. A later listing is left out, so a short
    return is not averaged with the rest of the window.
    """
    arrays = [a for a in arrays if isinstance(a, list) and len(a) > 1 and covers_window(a)]
    if not arrays:
        return []
    length = len(arrays[0])
    bases = [first_finite(a) for a in arrays]
    out = []
    for i in range(length):
        total = 0.0
        count = 0
        for series, base in zip(arrays, bases):
            if not base or len(series) != length:
                continue
            v = series[i]
            if not is_num(v):
                continue
            total += float(v) / base * 100.0
            count += 1
        out.append(total / count if count else None)
    return out


def idx100(values):
    """idx100 on the page. A zero base maps finite points to 100, as !b does."""
    base = None
    for v in values:
        if is_num(v):
            base = float(v)
            break
    if not base:
        return [100.0 if is_num(v) else None for v in values]
    return [None if not is_num(v) else float(v) / base * 100.0 for v in values]


def _pack(value):
    if isinstance(value, dict) and value.get("dates") and value.get("series") and value.get("benches"):
        return value
    return None


def resolve_pack(data, range_key):
    """Daily bars for 1M–6M when the file has them; otherwise the weekly series."""
    weekly = _pack(data.get("weekly"))
    if weekly is None:
        weekly = _pack(data)
    daily = _pack(data.get("daily"))
    if range_key in DAILY_RANGES and daily is not None:
        return daily, True
    if weekly is None:
        sys.exit("data.json has no weekly series")
    return weekly, False


def slice_series(values, i0, n):
    if not isinstance(values, list):
        return [None] * n
    part = list(values[i0:i0 + n])
    if len(part) < n:
        part.extend([None] * (n - len(part)))
    return part[:n]


def end_index(dates, asof):
    """Last bar on or before asof. -1 when every bar is later.

    `asof` of None is the latest bar. Same binary search as resolveEndIndex
    on the page: ISO dates compare in chronological order.
    """
    if not dates:
        return -1
    if not asof:
        return len(dates) - 1
    target = str(asof)[:10]
    lo, hi = 0, len(dates)
    while lo < hi:
        mid = (lo + hi) // 2
        if str(dates[mid])[:10] <= target:
            lo = mid + 1
        else:
            hi = mid
    return lo - 1


def window_bounds(n, win, end):
    """Inclusive end index to a slice [i0, i1).

    Matches windowedCurrent. A missing end (nothing on or before the date,
    or a one-bar end) uses the earliest end that still fills the window.
    The slice keeps at least two bars when the series has them. An end inside
    the series but before a full window stays put, so the page can show a
    short history instead of jumping forward.
    """
    if n <= 0:
        return 0, 0
    earliest = min(n - 1, max(win - 1, 1 if n > 1 else 0))
    if end is None or end < 0 or (n > 1 and end < 1):
        end = earliest
    end = min(max(int(end), 0), n - 1)
    i1 = end + 1
    i0 = max(0, i1 - win)
    if i1 - i0 < 2 and n >= 2:
        i0 = max(0, i1 - 2)
        if i1 - i0 < 2:
            i1 = min(n, i0 + 2)
    return i0, i1


def window_view(data, range_key, asof=None):
    pack, daily = resolve_pack(data, range_key)
    dates = pack["dates"]
    win = window_points(range_key, daily)
    i0, i1 = window_bounds(len(dates), win, end_index(dates, asof))
    n = i1 - i0
    companies = {}
    for tk, _color in COMPANIES:
        raw = pack.get("series", {}).get(tk)
        if isinstance(raw, list) and len(raw) > 1:
            companies[tk] = slice_series(raw, i0, n)
    benches = {}
    for tk, _label, _color, _dash in BENCHES:
        raw = pack.get("benches", {}).get(tk)
        if isinstance(raw, list) and len(raw) > 1:
            benches[tk] = slice_series(raw, i0, n)
    return {
        "dates": dates[i0:i1],
        "daily": daily,
        "companies": companies,
        "benches": benches,
    }


def human_date(iso):
    try:
        day = datetime.date.fromisoformat(iso[:10])
    except ValueError:
        return iso
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    return f"{day.day} {months[day.month - 1]} {day.year}"


def as_of_label(human):
    return "AS OF " + human.upper()


def card_copy(headline, agg, as_of, exclusion_note=""):
    title = headline if len(headline) <= 70 else headline[:69].rstrip() + "…"
    if agg == "combined":
        detail = (
            f"Equal-weight AI stack versus the S&P 500, Dow, and Nasdaq-100, "
            f"indexed to 100, through {as_of}."
        )
    else:
        detail = (
            f"Seven stocks versus the S&P 500, the Dow, and the Nasdaq-100, "
            f"indexed to 100, through {as_of}."
        )
    # The long detail plus the note is a few characters over 200. The middle
    # line keeps the S&P comparison and the note, which is what a share shows.
    medium = (
        f"Equal-weight vs the S&P 500, Dow, and Nasdaq-100, "
        f"indexed to 100, through {as_of}."
    )
    short = f"Equal-weight, indexed to 100, through {as_of}."
    description = f"{headline}. {detail}"
    if exclusion_note:
        full = f"{headline}. {detail} {exclusion_note}"
        mid = f"{headline}. {medium} {exclusion_note}"
        if len(full) <= 200:
            description = full
        elif len(mid) <= 200:
            description = mid
        else:
            description = f"{headline}. {short} {exclusion_note}"
    if len(description) > 200:
        room = 200 - len(headline) - 2
        if room < 16:
            description = (headline[:199].rstrip() + "…") if len(headline) > 200 else headline
        else:
            description = f"{headline}. {detail[:room - 1].rstrip()}…"
    # Alt text is the headline itself, so the image description matches the page.
    return title, description, headline


def _line(key, label, color, dash, width, raw, listed=None):
    change = pct_change(raw)
    t = tenths(change)
    row = {
        "key": key,
        "label": label,
        "color": color,
        "dash": dash,
        "width": width,
        "indexed": idx100(raw),
        "tenths": t,
        "pct": fmt_tenths(t, "%"),
    }
    if listed:
        row["listed"] = listed
    return row


def build_view(data, range_key, agg, asof=None):
    if range_key not in RANGE_MONTHS:
        sys.exit(f"unknown range {range_key}")
    if agg not in AGGS:
        sys.exit(f"unknown agg {agg}")
    window = window_view(data, range_key, asof)
    dates = window["dates"]
    if len(dates) < 2 or not window["companies"]:
        sys.exit(f"not enough data to draw {range_key} {agg}")
    tickers = [tk for tk, _ in COMPANIES if tk in window["companies"]]
    note = coverage_notes(tickers, window["companies"], dates, range_key, data)
    members = count_covering(tickers, window["companies"])
    stack_raw = composite_index([window["companies"][tk] for tk in tickers])
    bench_raw = composite_index([window["benches"][tk] for tk, *_ in BENCHES if tk in window["benches"]])
    stack = tenths(pct_change(stack_raw))
    indexes = tenths(pct_change(bench_raw))
    spread = None if stack is None or indexes is None else stack - indexes
    as_of = human_date(dates[-1])
    headline = pull_sentence(stack, indexes, spread, range_key)
    title, description, alt = card_copy(headline, agg, as_of, note)

    if agg == "combined":
        # Indexes underneath, the AI stack on top. Same two series as the page.
        lines = []
        if bench_raw:
            lines.append(_line("BMK", "Indexes", BMK_COLOR, BMK_DASH, BMK_WIDTH, bench_raw))
        if stack_raw:
            lines.append(_line("AI stack", "AI stack", CMP_COLOR, None, CMP_WIDTH, stack_raw))
    else:
        lines = []
        for tk, _label, color, dash in BENCHES:
            raw = window["benches"].get(tk)
            if raw:
                lines.append(_line(tk, tk, color, dash, 2.15, raw))
        for tk, color in COMPANIES:
            raw = window["companies"].get(tk)
            if raw:
                listed = None if covers_window(raw) else listing_iso(data, tk, raw, dates)
                lines.append(_line(tk, tk, color, None, 2.3, raw, listed=listed))
    if not lines:
        sys.exit(f"no lines to draw for {range_key} {agg}")
    return {
        "range": range_key,
        "agg": agg,
        "daily": window["daily"],
        "dates": dates,
        "as_of": as_of,
        "headline": headline,
        "title": title,
        "description": description,
        "alt": alt,
        "stack": stack,
        "indexes": indexes,
        "spread": spread,
        "member_count": members,
        "exclusion_note": note,
        "lines": lines,
    }


def _polyline(indexed, x_of, y_of):
    runs, run = [], []
    for i, v in enumerate(indexed):
        if v is None or not is_num(v):
            if len(run) > 1:
                runs.append(run)
            run = []
            continue
        run.append((x_of(i), y_of(v)))
    if len(run) > 1:
        runs.append(run)
    return runs


def _stroke(draw, runs, color, width, dash=None):
    width = max(1, int(round(width)))
    for pts in runs:
        scaled = [(px(x), px(y)) for x, y in pts]
        if not dash:
            draw.line(scaled, fill=color, width=width, joint="curve")
            continue
        dash_px, gap_px = dash
        on, remain = True, dash_px
        for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
            dist = math.hypot(x1 - x0, y1 - y0)
            if dist == 0:
                continue
            ux, uy = (x1 - x0) / dist, (y1 - y0) / dist
            pos = 0.0
            while pos < dist - 0.01:
                step = min(remain, dist - pos)
                a = (px(x0 + ux * pos), px(y0 + uy * pos))
                b = (px(x0 + ux * (pos + step)), px(y0 + uy * (pos + step)))
                if on and step > 0.2:
                    draw.line([a, b], fill=color, width=width)
                pos += step
                remain -= step
                if remain <= 0.05:
                    on = not on
                    remain = dash_px if on else gap_px


def _tracked(draw, x, y, s, fnt, fill, tracking):
    for ch in s:
        draw.text((px(x), px(y)), ch, font=fnt, fill=fill, anchor="lt")
        x += text_width(fnt, ch) + tracking
    return x


def _glow(base):
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)

    def blob(cx, cy, radius, rgb, peak):
        for i in range(16, 0, -1):
            rr = radius * i / 16
            alpha = int(peak * (i / 16) ** 2)
            d.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), fill=(*rgb, alpha))

    blob(px(1040), px(-30), px(460), GOLD, 22)
    blob(px(80), px(700), px(380), GREEN, 16)
    return Image.alpha_composite(base.convert("RGBA"), overlay).convert("RGB")


def _signed_color(t):
    if t is None:
        return DIM
    return RED if _neg_tenths(t) else GREEN


def headline_layout(model):
    """Two lines that join, with a space, back into the page headline.

    Line 1 is the two moves. Line 2 is the horizon and the spread.
    """
    stack_s = fmt_tenths(model["stack"], "%")
    index_s = fmt_tenths(model["indexes"], "%")
    line1 = [
        ("AI stack ", INK),
        (stack_s, _signed_color(model["stack"])),
        (" vs indexes ", INK),
        (index_s, _signed_color(model["indexes"])),
    ]
    line2 = [("over " + model["range"], DIM)]
    if model["spread"] is not None:
        # Same characters as pullSentence, so the two lines read as the page headline.
        line2.append((f" {MID} spread ", DIM))
        line2.append((fmt_tenths(model["spread"], " pts"), _signed_color(model["spread"])))
    max_w = W - MARGIN * 2
    size = 46
    while size > 30:
        fnt = font("display", size)
        width = sum(text_width(fnt, text) for text, _fill in line1)
        if width <= max_w:
            break
        size -= 2
    else:
        fnt = font("display", size)
    return {"size": size, "font": fnt, "line1": line1, "line2": line2, "max_w": max_w}


def _draw_segments(draw, x, y, segments, fnt, anchor):
    for text, fill in segments:
        draw.text((px(x), px(y)), text, font=fnt, fill=fill, anchor=anchor)
        x += text_width(fnt, text)
    return x


def _x_ticks(n, daily):
    """Same tick count as drawFrame: min(8, max(2, floor(n / minGap)))."""
    min_gap = 15 if daily else 4
    xticks = min(8, max(2, math.floor(n / min_gap) if min_gap else 2))
    out = []
    for k in range(xticks + 1):
        i = js_round(n * k / xticks) if xticks else 0
        if not out or out[-1] != i:
            out.append(i)
    return out


def _month_label(iso, with_year):
    day = datetime.date.fromisoformat(iso[:10])
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    label = months[day.month - 1]
    if with_year:
        label += " '" + str(day.year)[2:]
    return label


def _mark_width(dash):
    return 22 if dash else 12


def _legend_rows(items, legend_font, max_w):
    """items: (label, pct, color, dash, tenths). Companies first, benches follow."""
    gap = 20

    def piece_width(label, pct, dash):
        return _mark_width(dash) + 8 + text_width(legend_font, label + " " + pct)

    pieces = []
    for label, pct, color, dash, t in items:
        pieces.append((label, pct, color, dash, t, piece_width(label, pct, dash)))

    def row_width(row):
        if not row:
            return 0
        return sum(p[-1] for p in row) + gap * (len(row) - 1)

    # One row when it fits. Otherwise stocks, then benchmarks, each wrapped.
    if row_width(pieces) <= max_w:
        return [pieces]
    rows = []
    row = []
    for piece in pieces:
        if row and row_width(row + [piece]) > max_w:
            rows.append(row)
            row = []
        row.append(piece)
    if row:
        rows.append(row)
    return rows


def _wrap_words(text, fnt, max_w):
    if not text:
        return []
    words = text.split(" ")
    lines, cur = [], ""
    for word in words:
        trial = word if not cur else cur + " " + word
        if cur and text_width(fnt, trial) > max_w:
            lines.append(cur)
            cur = word
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines


def _draw_listing(draw, point, color, label, fnt, bounds):
    """Small marker on the first point of a name that lists inside the window."""
    x, y = point
    r = px(3.2)
    draw.ellipse((px(x) - r, px(y) - r, px(x) + r, px(y) + r), fill=color)
    plot_l, plot_t, plot_r, plot_b = bounds
    tw = text_width(fnt, label)
    lx, ly = x + 6, y - 13
    anchor = "lt"
    if lx + tw > plot_r - 2:
        lx = x - 6
        anchor = "rt"
    if ly < plot_t + 1:
        ly = min(y + 4, plot_b - 14)
    for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
        draw.text((px(lx + dx), px(ly + dy)), label, font=fnt, fill=PANEL, anchor=anchor)
    draw.text((px(lx), px(ly)), label, font=fnt, fill=color, anchor=anchor)


def draw_card(model):
    im = Image.new("RGB", (px(W), px(H)), BG)
    im = _glow(im)
    draw = ImageDraw.Draw(im)
    draw.rectangle((0, 0, px(W), px(4)), fill=GOLD)

    mono = font("mono", 13)
    italic = font("italic", 16)
    layout = headline_layout(model)
    display = layout["font"]
    sub_font = font("display", max(22, layout["size"] - 16))

    _tracked(draw, MARGIN, 26, BRAND, mono, GOLD, BRAND_TRACKING)
    date_s = as_of_label(model["as_of"])
    draw.text((px(W - MARGIN), px(26)), date_s, font=mono, fill=FAINT, anchor="rt")
    draw.text((px(MARGIN), px(50)), TAGLINE, font=italic, fill=GOLD, anchor="lt")

    # Headline shares one baseline so the colored figures sit in the sentence.
    head_y = 118
    _draw_segments(draw, MARGIN, head_y, layout["line1"], display, "ls")
    sub_y = head_y + 36
    _draw_segments(draw, MARGIN + 2, sub_y, layout["line2"], sub_font, "ls")

    card_top = 168
    card = (36, card_top, W - 36, H - 20)
    draw.rounded_rectangle(
        (px(card[0]), px(card[1]), px(card[2]), px(card[3])),
        radius=px(16),
        fill=PANEL,
        outline=LINE,
        width=max(1, SCALE),
    )

    axis_font = font("mono", 12)
    caption = font("mono", 11)
    note_font = font("mono", 12)
    cap = "INDEXED TO 100"
    note = model.get("exclusion_note") or ""
    if note and model.get("member_count") is not None:
        n = model["member_count"]
        cap += f"  {MID}  {n} " + ("NAME" if n == 1 else "NAMES")
    draw.text((px(card[0] + 22), px(card_top + 16)), cap, font=caption, fill=FAINT, anchor="lt")
    view_label = ("COMBINED" if model["agg"] == "combined" else "INDIVIDUAL") + "  " + MID + "  " + model["range"]
    draw.text((px(card[2] - 22), px(card_top + 16)), view_label, font=caption, fill=FAINT, anchor="rt")
    note_lines = _wrap_words(note, note_font, (card[2] - card[0]) - 44)
    for i, line in enumerate(note_lines):
        draw.text((px(card[0] + 22), px(card_top + 32 + i * 15)), line, font=note_font, fill=GOLD, anchor="lt")
    note_h = 16 * len(note_lines)

    legend_font = font("mono", 15 if model["agg"] == "combined" else 13)
    items = [(ln["label"], ln["pct"], ln["color"], ln["dash"], ln["tenths"]) for ln in model["lines"]]
    # Legend reads in story order: AI stack then indexes, stocks then benchmarks.
    if model["agg"] == "combined":
        items = list(reversed(items))
    else:
        stocks = [it for it in items if it[3] is None]
        benches = [it for it in items if it[3] is not None]
        items = stocks + benches
    max_legend = (card[2] - card[0]) - 48
    rows = _legend_rows(items, legend_font, max_legend)
    legend_block = 18 + len(rows) * 26
    plot_l, plot_r = 108, W - 64
    plot_t = card_top + 46 + note_h
    plot_b = card[3] - legend_block - 28
    dates = model["dates"]
    n = len(dates) - 1
    indexed = []
    for ln in model["lines"]:
        vals = list(ln["indexed"])
        if len(vals) < len(dates):
            vals = vals + [None] * (len(dates) - len(vals))
        indexed.append(vals[: len(dates)])

    y_min, y_max = math.inf, -math.inf
    for vals in indexed:
        for v in vals:
            if is_num(v):
                y_min = min(y_min, v)
                y_max = max(y_max, v)
    if y_min == math.inf:
        y_min, y_max = 90.0, 110.0
    if y_min == y_max:
        y_min -= 1
        y_max += 1
    pad = (y_max - y_min) * 0.07
    y_min -= pad
    y_max += pad

    def x_of(i):
        return plot_l + (0 if n == 0 else i / n) * (plot_r - plot_l)

    def y_of(v):
        return plot_t + (1 - (v - y_min) / (y_max - y_min)) * (plot_b - plot_t)

    for k in range(6):
        v = y_min + (y_max - y_min) * k / 5
        y = y_of(v)
        draw.line((px(plot_l), px(y), px(plot_r), px(y)), fill=GRID, width=max(1, SCALE))
        expanded = Decimal(format(float(v), ".10f"))
        label = str(int(expanded.quantize(Decimal("1"), rounding=ROUND_HALF_UP)))
        draw.text((px(plot_l - 12), px(y)), label, font=axis_font, fill=FAINT, anchor="rm")

    ticks = _x_ticks(n, model["daily"])
    placed_right = None
    last_year = None
    last_full = None
    for idx, i in enumerate(ticks):
        iso = dates[min(i, len(dates) - 1)]
        day = datetime.date.fromisoformat(iso[:10])
        show_year = last_year is None or last_year != day.year
        label = _month_label(iso, show_year)
        if label == last_full:
            last_year = day.year
            continue
        x = x_of(i)
        label_w = text_width(axis_font, label)
        anchor = "mt"
        left = x - label_w / 2
        if idx == 0 and left < card[0] + 12:
            anchor = "lt"
            left = x
        elif idx == len(ticks) - 1 and left + label_w > card[2] - 12:
            anchor = "rt"
            left = x - label_w
        right = left + label_w
        if placed_right is not None and left < placed_right + 10:
            continue
        draw.text((px(x), px(plot_b + 12)), label, font=axis_font, fill=FAINT, anchor=anchor)
        placed_right = right
        last_year = day.year
        last_full = label

    list_font = font("mono", 11)
    for i, ln in enumerate(model["lines"]):
        runs = _polyline(indexed[i], x_of, y_of)
        _stroke(draw, runs, ln["color"], ln["width"] * SCALE, ln["dash"])
        if runs and model["agg"] == "combined":
            ex, ey = runs[-1][-1]
            r = px(4.2 if ln["dash"] is None else 3.4)
            draw.ellipse((px(ex) - r, px(ey) - r, px(ex) + r, px(ey) + r), fill=ln["color"])
        elif runs and model["agg"] == "individual" and ln.get("listed"):
            _draw_listing(
                draw,
                runs[0][0],
                ln["color"],
                "listed " + fmt_month_day(ln["listed"], False),
                list_font,
                (plot_l, plot_t, plot_r, plot_b),
            )

    legend_top = plot_b + 40
    gap = 20
    for r_i, row in enumerate(rows):
        width = sum(p[-1] for p in row) + gap * (len(row) - 1)
        x = card[0] + ((card[2] - card[0]) - width) / 2
        y = legend_top + r_i * 26
        for label, pct, color, dash, t, pw in row:
            mark = _mark_width(dash)
            if dash:
                _stroke(draw, [[(x, y + 7), (x + mark, y + 7)]], color, 2.4 * SCALE, dash)
            else:
                draw.rounded_rectangle(
                    (px(x), px(y + 2), px(x + mark), px(y + 14)),
                    radius=px(2),
                    fill=color,
                )
            pct_color = _signed_color(t)
            name_w = text_width(legend_font, label + " ")
            draw.text((px(x + mark + 8), px(y)), label + " ", font=legend_font, fill=INK, anchor="lt")
            draw.text((px(x + mark + 8 + name_w), px(y)), pct, font=legend_font, fill=pct_color, anchor="lt")
            x += pw + gap

    return im.resize((W, H), Image.Resampling.LANCZOS)


# pngquant's quality window. 70–95 keeps the type and the gold glow readable
# and is what the deploy log's "before" (optimized truecolor) compares against.
PNGQUANT_QUALITY = "70-95"

_COMPRESS = {"raw": 0, "small": 0, "n": 0, "methods": {}}


def reset_compress_stats():
    _COMPRESS["raw"] = 0
    _COMPRESS["small"] = 0
    _COMPRESS["n"] = 0
    _COMPRESS["methods"] = {}


def note_compress(raw_n, small_n, method):
    _COMPRESS["raw"] += raw_n
    _COMPRESS["small"] += small_n
    _COMPRESS["n"] += 1
    _COMPRESS["methods"][method] = _COMPRESS["methods"].get(method, 0) + 1


def compress_report():
    n = _COMPRESS["n"]
    if not n:
        return "compress: no cards"
    raw, small = _COMPRESS["raw"], _COMPRESS["small"]
    methods = ", ".join(f"{name} {count}" for name, count in sorted(_COMPRESS["methods"].items()))
    ratio = small / raw if raw else 1
    return (
        f"compress: {n} pngs {raw / 1e6:.2f} MB → {small / 1e6:.2f} MB "
        f"({ratio:.0%} of optimized truecolor; {methods})"
    )


def _png_truecolor(image):
    buf = io.BytesIO()
    image.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _png_palette(image):
    """256-color fallback when pngquant is not installed. Same dither, still legible."""
    quant = image.quantize(
        colors=256,
        method=Image.Quantize.FASTOCTREE,
        dither=Image.Dither.FLOYDSTEINBERG,
    )
    buf = io.BytesIO()
    quant.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def _pngquant(raw):
    exe = shutil.which("pngquant")
    if not exe:
        return None
    proc = subprocess.run(
        [exe, "--quality", PNGQUANT_QUALITY, "--speed", "3", "--force", "-"],
        input=raw,
        capture_output=True,
    )
    # 99 means the quality floor could not be met. Anything else non-zero is a failure.
    if proc.returncode != 0 or not proc.stdout.startswith(b"\x89PNG"):
        return None
    return proc.stdout


def compress_png(image):
    """Return (truecolor_bytes, stored_bytes, method). Stored is never larger than truecolor."""
    raw = _png_truecolor(image)
    small = _pngquant(raw)
    method = "pngquant"
    if small is None:
        small = _png_palette(image)
        method = "pillow-octree-256"
    if len(small) >= len(raw):
        return raw, raw, "optimize"
    return raw, small, method


def png_bytes(image):
    raw, small, method = compress_png(image)
    note_compress(len(raw), len(small), method)
    return small


def stamp_html(html_text, title, description, alt, image_url):
    values = {
        "og:title": title,
        "og:description": description,
        "og:image": image_url,
        "og:image:secure_url": image_url,
        "og:image:alt": alt,
        "description": description,
        "twitter:title": title,
        "twitter:description": description,
        "twitter:image": image_url,
        "twitter:image:alt": alt,
    }
    for attr, key in STAMPED:
        pattern = re.compile(
            r"(<meta\b[^>]*?\b"
            + attr
            + r'\s*=\s*"'
            + re.escape(key)
            + r'"[^>]*?\bcontent\s*=\s*")[^"]*(")',
            re.IGNORECASE,
        )
        html_text, n = pattern.subn(
            lambda m, v=values[key]: m.group(1) + html.escape(v, quote=True) + m.group(2),
            html_text,
            count=1,
        )
        if n != 1:
            sys.exit(f"did not find a single <meta {attr}=\"{key}\" content=\"…\"> to stamp")
    if 'content="summary_large_image"' not in html_text:
        sys.exit("twitter:card=summary_large_image is missing")
    if not image_url.startswith("https://"):
        sys.exit("card image URL is not absolute")
    return html_text


def draw_neutral_card():
    """Branding only. No percent, no date, no index level — nothing X could cache as a number."""
    im = Image.new("RGB", (px(W), px(H)), BG)
    im = _glow(im)
    draw = ImageDraw.Draw(im)
    draw.rectangle((0, 0, px(W), px(4)), fill=GOLD)
    mono = font("mono", 13)
    _tracked(draw, MARGIN, 48, BRAND, mono, GOLD, BRAND_TRACKING)
    display = italic = None
    size = 72
    while size > 36:
        display = font("display", size)
        italic = font("italic", size)
        width = text_width(display, "AI Market ") + text_width(italic, "Pull")
        if width <= W - MARGIN * 2:
            break
        size -= 2
    y = 220
    x = MARGIN
    draw.text((px(x), px(y)), "AI Market ", font=display, fill=INK, anchor="lt")
    x += text_width(display, "AI Market ")
    draw.text((px(x), px(y)), "Pull", font=italic, fill=GOLD, anchor="lt")
    sub_size = 22
    while sub_size > 14 and text_width(font("italic", sub_size), TAGLINE) > W - MARGIN * 2:
        sub_size -= 1
    sub = font("italic", sub_size)
    draw.text((px(MARGIN), px(y + size + 18)), TAGLINE, font=sub, fill=GOLD, anchor="lt")
    rule_y = y + size + 62
    draw.line((px(MARGIN), px(rule_y), px(MARGIN + 160), px(rule_y)), fill=GOLD, width=max(1, SCALE))
    return im.resize((W, H), Image.Resampling.LANCZOS)


NEUTRAL_TITLE = "AI Market Pull"
NEUTRAL_DESCRIPTION = TAGLINE + "."
NEUTRAL_ALT = "AI Market Pull. " + TAGLINE + "."


def stub_html(model, image_url, origin, asof=None):
    """A share page X can read, which sends a person on to the chart.

    Dated stubs set asof from the path and ignore a query asof, so the card
    and the chart are the same day. Undated stubs leave asof unset and still
    pass a query asof through, which is how an old link can name a day.
    """
    origin = origin.rstrip("/")
    range_key = model["range"]
    agg = model["agg"]
    if asof:
        dest = f"range={range_key}&agg={agg}&asof={asof}"
        refresh = "../../../?" + dest
        stub_url = f"{origin}/s/{asof}/{range_key}-{agg}/"
        up = "../../../"
        skip = 'if (key === "range" || key === "agg" || key === "asof") return;'
    else:
        dest = f"range={range_key}&agg={agg}"
        refresh = "../../?" + dest
        stub_url = f"{origin}/s/{range_key}-{agg}/"
        up = "../../"
        skip = 'if (key === "range" || key === "agg") return;'
    title = model["title"]
    description = model["description"]
    alt = model["alt"]
    e = lambda s: html.escape(s, quote=True)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<meta name="robots" content="noindex" />
<title>{e(title)}</title>
<meta name="description" content="{e(description)}" />
<meta property="og:type" content="website" />
<meta property="og:site_name" content="AI Market Pull" />
<meta property="og:url" content="{e(stub_url)}" />
<meta property="og:title" content="{e(title)}" />
<meta property="og:description" content="{e(description)}" />
<meta property="og:image" content="{e(image_url)}" />
<meta property="og:image:secure_url" content="{e(image_url)}" />
<meta property="og:image:type" content="image/png" />
<meta property="og:image:width" content="1200" />
<meta property="og:image:height" content="628" />
<meta property="og:image:alt" content="{e(alt)}" />
<meta name="twitter:card" content="summary_large_image" />
<meta name="twitter:title" content="{e(title)}" />
<meta name="twitter:description" content="{e(description)}" />
<meta name="twitter:image" content="{e(image_url)}" />
<meta name="twitter:image:alt" content="{e(alt)}" />
<meta http-equiv="refresh" content="0;url={e(refresh)}" />
<script>
(function () {{
  var dest = new URLSearchParams({json.dumps(dest)});
  var extra = new URLSearchParams(location.search);
  extra.forEach(function (value, key) {{
    {skip}
    dest.set(key, value);
  }});
  var path = location.pathname.replace(/\\/index\\.html$/i, "/");
  var root = path.replace(/\\/s\\/(?:\\d{{4}}-\\d{{2}}-\\d{{2}}\\/)?[^/]+\\/?$/, "/");
  if (root === path) root = "{up}";
  var target = root + "?" + dest.toString();
  if (location.hash) target += location.hash;
  location.replace(target);
}})();
</script>
</head>
<body style="background:#0d0f14;color:#e9e4d8;font-family:Georgia,serif;margin:48px">
<p><a href="{e(refresh)}" style="color:#e8b84b">Continue to AI Market Pull</a></p>
</body>
</html>
"""


def fallback_html(image_url, origin):
    """What GitHub Pages serves when a dated stub was not built.

    The tags point at the neutral card. The script reads the date out of the
    requested path — Pages keeps that URL — and opens the chart with asof.
    There is no meta refresh: a crawler that followed one would land on the
    latest card and show today's numbers for an old link.
    """
    origin = origin.rstrip("/")
    e = lambda s: html.escape(s, quote=True)
    title, description, alt = NEUTRAL_TITLE, NEUTRAL_DESCRIPTION, NEUTRAL_ALT
    home = origin + "/"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<meta name="robots" content="noindex" />
<title>{e(title)}</title>
<meta name="description" content="{e(description)}" />
<meta property="og:type" content="website" />
<meta property="og:site_name" content="AI Market Pull" />
<meta property="og:title" content="{e(title)}" />
<meta property="og:description" content="{e(description)}" />
<meta property="og:image" content="{e(image_url)}" />
<meta property="og:image:secure_url" content="{e(image_url)}" />
<meta property="og:image:type" content="image/png" />
<meta property="og:image:width" content="1200" />
<meta property="og:image:height" content="628" />
<meta property="og:image:alt" content="{e(alt)}" />
<meta name="twitter:card" content="summary_large_image" />
<meta name="twitter:title" content="{e(title)}" />
<meta name="twitter:description" content="{e(description)}" />
<meta name="twitter:image" content="{e(image_url)}" />
<meta name="twitter:image:alt" content="{e(alt)}" />
<script>
(function () {{
  var path = location.pathname.replace(/\\/index\\.html$/i, "/");
  var m = path.match(/\\/s\\/(\\d{{4}}-\\d{{2}}-\\d{{2}})\\/(1M|3M|6M|1Y|3Y|10Y)-(combined|individual)\\/?$/);
  var go = document.getElementById("go");
  if (!m) return;
  var dest = new URLSearchParams("range=" + m[2] + "&agg=" + m[3] + "&asof=" + m[1]);
  var extra = new URLSearchParams(location.search);
  extra.forEach(function (value, key) {{
    if (key === "range" || key === "agg" || key === "asof") return;
    dest.set(key, value);
  }});
  var root = path.replace(/\\/s\\/\\d{{4}}-\\d{{2}}-\\d{{2}}\\/(?:1M|3M|6M|1Y|3Y|10Y)-(?:combined|individual)\\/?$/, "/");
  if (root === path) root = "/";
  var target = root + "?" + dest.toString();
  if (location.hash) target += location.hash;
  if (go) go.setAttribute("href", target);
  location.replace(target);
}})();
</script>
</head>
<body style="background:#0d0f14;color:#e9e4d8;font-family:Georgia,serif;margin:48px">
<p>This share is older than the cards baked for the recent trading days.</p>
<p><a id="go" href="{e(home)}" style="color:#e8b84b">Continue to AI Market Pull</a></p>
</body>
</html>
"""


def _iso(value):
    return str(value)[:10]


def calendar_dates(data):
    """Union of daily and weekly bars, so a Monday the weekly series owns is included."""
    if not isinstance(data, dict):
        return []
    found = []
    weekly = _pack(data.get("weekly"))
    if weekly is None:
        weekly = _pack(data)
    for pack in (_pack(data.get("daily")), weekly):
        if not pack:
            continue
        for day in pack.get("dates") or []:
            found.append(_iso(day))
    return sorted(set(found))


def recent_trading_days(data, history_days):
    """Trading days in the last `history_days` calendar days, ending on the latest bar.

    The window is inclusive: the latest bar and the day `history_days - 1`
    before it. This is the seed and catch-up window, not the 3-year retention.
    """
    if not history_days or history_days <= 0:
        return []
    dates = calendar_dates(data)
    if not dates:
        return []
    anchor = datetime.date.fromisoformat(dates[-1])
    start = (anchor - datetime.timedelta(days=history_days - 1)).isoformat()
    end = anchor.isoformat()
    return [day for day in dates if start <= day <= end]


def _store_png(site, blob, prefix, cache):
    """Write a PNG once. A later card with the same bytes reuses the file."""
    digest = hashlib.sha256(blob).hexdigest()
    hit = cache.get(digest)
    if hit:
        return hit
    name = f"{prefix}-{digest[:10]}.png"
    (site / name).write_bytes(blob)
    cache[digest] = name
    return name


def _write_stub(site, model, image_url, origin, asof=None):
    range_key = model["range"]
    agg = model["agg"]
    stub_dir = site / "s" / asof / f"{range_key}-{agg}" if asof else site / "s" / f"{range_key}-{agg}"
    stub_dir.mkdir(parents=True, exist_ok=True)
    (stub_dir / "index.html").write_text(stub_html(model, image_url, origin, asof=asof), encoding="utf-8")


def write_site(data, site, html_path, origin, history_days=HISTORY_DAYS):
    t0 = time.perf_counter()
    reset_compress_stats()
    origin = origin.rstrip("/")
    site = Path(site)
    site.mkdir(parents=True, exist_ok=True)
    for stale in site.glob("og-*.png"):
        stale.unlink()
    stub_root = site / "s"
    if stub_root.exists():
        shutil.rmtree(stub_root)
    cache = {}
    # (range, agg, snapped end date) -> absolute image URL. The same end bar
    # is one drawing, shared by every request date that snaps to it.
    image_for_end = {}
    models = {}
    images = {}
    draws = 0

    def card_for(range_key, agg, asof):
        nonlocal draws
        model = build_view(data, range_key, agg, asof)
        end = _iso(model["dates"][-1])
        key = (range_key, agg, end)
        if key not in image_for_end:
            prefix = f"og-{range_key}-{agg}" if asof is None else f"og-{end}-{range_key}-{agg}"
            image = draw_card(model)
            if image.size != (W, H):
                sys.exit(f"{range_key} {agg} card is {image.size}, expected {(W, H)}")
            name = _store_png(site, png_bytes(image), prefix, cache)
            image_for_end[key] = f"{origin}/{name}"
            draws += 1
        return model, image_for_end[key]

    for range_key in RANGES:
        for agg in AGGS:
            model, image_url = card_for(range_key, agg, None)
            _write_stub(site, model, image_url, origin)
            models[(range_key, agg)] = model
            images[(range_key, agg)] = image_url
            print(f"{range_key} {agg}: {model['headline']}")
            print(f"  {image_url}")

    days = recent_trading_days(data, history_days)
    dated = 0
    for day in days:
        for range_key in RANGES:
            for agg in AGGS:
                model, image_url = card_for(range_key, agg, day)
                _write_stub(site, model, image_url, origin, asof=day)
                dated += 1
    if days:
        print(f"dated: {days[0]} → {days[-1]} ({len(days)} trading days, {dated} stubs)")
    else:
        print("dated: none")

    neutral = draw_neutral_card()
    if neutral.size != (W, H):
        sys.exit(f"neutral card is {neutral.size}, expected {(W, H)}")
    neutral_name = _store_png(site, png_bytes(neutral), "og-neutral", cache)
    neutral_url = f"{origin}/{neutral_name}"
    draws += 1
    (site / "404.html").write_text(fallback_html(neutral_url, origin), encoding="utf-8")
    print(f"neutral: {neutral_url}")

    default = models[(DEFAULT_RANGE, DEFAULT_AGG)]
    default_url = images[(DEFAULT_RANGE, DEFAULT_AGG)]
    if html_path:
        path = Path(html_path)
        if not path.is_file():
            sys.exit(f"missing {path} to stamp")
        stamped = stamp_html(path.read_text(encoding="utf-8"), default["title"], default["description"], default["alt"], default_url)
        path.write_text(stamped, encoding="utf-8")
        print(f"stamped {path} with {DEFAULT_RANGE} {DEFAULT_AGG}")

    elapsed = time.perf_counter() - t0
    pngs = [p for p in site.glob("og-*.png") if p.is_file()]
    png_total = sum(p.stat().st_size for p in pngs)
    stub_files = list(stub_root.rglob("*.html")) if stub_root.is_dir() else []
    stub_total = sum(p.stat().st_size for p in stub_files)
    print(
        f"render {elapsed:.2f}s · {draws} cards drawn · "
        f"{len(pngs)} pngs {png_total / 1e6:.2f} MB · "
        f"{len(stub_files)} stubs {stub_total / 1e6:.2f} MB"
    )
    print(compress_report())
    return models, images


def _walk(n, start, end):
    return [round(start + (end - start) * i / (n - 1), 6) for i in range(n)]


def _weekdays(end, n):
    days = []
    d = end
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= datetime.timedelta(days=1)
    days.reverse()
    return [day.isoformat() for day in days]


def _mondays(end, n):
    d = end
    while d.weekday() != 0:
        d -= datetime.timedelta(days=1)
    start = d - datetime.timedelta(days=7 * (n - 1))
    return [(start + datetime.timedelta(days=7 * i)).isoformat() for i in range(n)]


def _fixture():
    """Daily and weekly series whose 1M and 1Y windows have known returns.

    The bars before each window are a distractor, so the wrong horizon
    produces a different headline. ANT lists near the end of the 1M window.
    """
    daily_n, weekly_n = 40, 80
    daily_dates = _weekdays(datetime.date(2026, 12, 3), daily_n)
    weekly_dates = _mondays(datetime.date(2026, 11, 30), weekly_n)

    def with_tail(n, tail, head):
        vals = [head] * n
        for i, v in enumerate(tail):
            vals[n - len(tail) + i] = v
        return vals

    def companies(n, win, start, end, head):
        tail = _walk(win, start, end)
        out = {tk: with_tail(n, tail, head) for tk, _ in COMPANIES if tk != "ANT"}
        ant_tail = _walk(6, start * 0.8, end * 0.8)
        ant = [None] * (n - 6) + ant_tail
        out["ANT"] = ant
        return out

    def benches(n, win, start, end, head):
        tail = _walk(win, start, end)
        return {tk: with_tail(n, tail, head) for tk, *_ in BENCHES}

    # 1M is the last 21 daily bars: stocks +10%, indexes +2%.
    daily = {
        "dates": daily_dates,
        "series": companies(daily_n, 21, 100, 110, 10),
        "benches": benches(daily_n, 21, 2000, 2040, 500),
    }
    # 1Y is the last 52 weekly bars: stocks +50%, indexes +10%.
    weekly = {
        "dates": weekly_dates,
        "series": companies(weekly_n, 52, 100, 150, 7),
        "benches": benches(weekly_n, 52, 1000, 1100, 50),
    }
    return {
        "meta": {"generated": "2026-12-03T21:17:00.000000Z", "end": daily_dates[-1]},
        "weekly": weekly,
        "daily": daily,
    }


def _expect(condition, message):
    if not condition:
        sys.exit(message)


def _js_coverage_test(html_text):
    """Run the page's own coverage helpers, not a second copy of the rule."""
    start = html_text.find("const MONTHS_SHORT=")
    end = html_text.find("function indexedLevel(")
    if start < 0 or end <= start:
        sys.exit("index.html coverage functions were not found for the JS test")
    body = html_text[start:end]
    script = body + r"""
function eq(got, expected, msg) {
  const a = JSON.stringify(got), b = JSON.stringify(expected);
  if (a !== b) { console.error(msg + ": " + a + " != " + b); process.exit(1); }
}
const late = compositeIndex([[100, 110, 120], [null, 50, 60]]);
if (late.length !== 3 || late.some(function (v, i) { return Math.abs(v - [100, 110, 120][i]) > 1e-9; })) {
  console.error("late listing: " + JSON.stringify(late));
  process.exit(1);
}
eq(compositeIndex([[null, 50, 60]]), [], "only late");
const both = compositeIndex([[100, 110], [80, 100]]);
if (both[0] !== 100 || Math.abs(both[1] - 117.5) > 1e-9) {
  console.error("covered " + JSON.stringify(both));
  process.exit(1);
}
eq(countCovering(["NVDA", "ANT"], {NVDA:[10, 11], ANT:[null, 12]}), 1, "count");
eq(coverageNotes(["ANT"], {ANT:[null, null, 97, 119]}, ["2026-11-04", "2026-11-05", "2026-11-19", "2026-12-03"], "1M"),
   "ANT not in the 1M average: listed Nov 19, 2026", "note");
eq(coverageNotes(["ANT"], {ANT:[null, null]}, ["2026-11-04", "2026-12-03"], "1M"),
   "ANT not in the 1M average: no close in this window", "no close");
eq(coverageNotes(["ANT", "NVDA"], {ANT:[97, 119], NVDA:[1, 2]}, ["2026-11-19", "2026-12-03"], "1M"), "", "quiet");
eq(preferListing("2026-11-19", "2026-11-16", "2026-11-16"), "2026-11-19", "monday stamp");
eq(preferListing("2026-11-26", "2026-10-26", "2026-11-26"), "2026-11-26", "on screen");
if (fmtMonthDay("2026-11-19", false) !== "Nov 19") { console.error("short date"); process.exit(1); }
"""
    # One eval so the function declarations and the assertions share a scope.
    runner = "eval(" + json.dumps(script) + ");\n"
    proc = __import__("subprocess").run(["node", "-e", runner], capture_output=True, text=True)
    if proc.returncode != 0:
        sys.exit("JS coverage test failed\n" + proc.stdout + proc.stderr)


def self_test():
    cases = {
        1.25: "+1.3%",
        -1.25: "-1.3%",
        1.35: "+1.4%",
        -1.35: "-1.4%",
        120.24860043647405: "+120.2%",
        -0.8536559881303085: "-0.9%",
        8.685577439011949: "+8.7%",
        -0.04: "-0.0%",
        0: "+0.0%",
    }
    for value, expected in cases.items():
        got = fmt_pct(value)
        _expect(got == expected, f"fmt_pct({value}) = {got}, expected {expected}")

    _expect(fmt_tenths(tenths(-4.94), "%") == f"{MINUS}4.9%", "tenths -4.94")
    _expect(fmt_tenths(tenths(-2.04), "%") == f"{MINUS}2.0%", "tenths -2.04")
    _expect(fmt_tenths(tenths(1.25), "%") == "+1.3%", "tenths 1.25")
    _expect(fmt_tenths(tenths(-1.25), "%") == f"{MINUS}1.3%", "tenths -1.25")
    _expect(fmt_tenths(tenths(-0.04), "%") == f"{MINUS}0.0%", "negative zero tenths")
    _expect(math.copysign(1.0, tenths(-0.04)) < 0, "tenths(-0.04) lost the sign")
    _expect(fmt_tenths(tenths(0), "%") == "+0.0%", "zero tenths")
    spread = tenths(-4.94) - tenths(-2.04)
    sample = pull_sentence(tenths(-4.94), tenths(-2.04), spread, "1M")
    expected_headline = f"AI stack {MINUS}4.9% vs indexes {MINUS}2.0% over 1M {MID} spread {MINUS}2.9 pts"
    _expect(sample == expected_headline, f"headline {sample!r} != {expected_headline!r}")

    _expect(window_points("1M", True) == 21, "1M daily window")
    _expect(window_points("3M", True) == 63, "3M daily window")
    _expect(window_points("6M", True) == 126, "6M daily window")
    _expect(window_points("1Y", False) == 52, "1Y weekly window")
    _expect(window_points("3Y", False) == 156, "3Y weekly window")
    _expect(window_points("10Y", False) == 520, "10Y weekly window")
    _expect(window_points("1M", False) == 4, "1M falls back to 4 weekly bars")

    # A later listing has no close on the first bar, so it is not in the average.
    mixed = composite_index([[100, 110, 120], [None, 50, 60]])
    _expect(len(mixed) == 3 and all(abs(a - b) < 1e-9 for a, b in zip(mixed, [100, 110, 120])), f"composite {mixed}")
    _expect(composite_index([[None, 50, 60]]) == [], "only a late listing should leave the average empty")
    both = composite_index([[100, 110], [80, 100]])
    _expect(both[0] == 100 and abs(both[1] - 117.5) < 1e-9, f"covered names stay in {both}")
    _expect(idx100(mixed)[0] == 100, "composite chart does not start at 100")
    _expect(not covers_window([None, 50, 60]) and covers_window([50, 60]), "covers_window")
    _expect(same_listing_week("2026-11-19", "2026-11-16"), "listing week")
    _expect(not same_listing_week("2026-11-26", "2026-10-26"), "different weeks")
    _expect(
        prefer_listing("2026-11-19", "2026-11-16", "2026-11-16") == "2026-11-19",
        "Monday stamp should defer to the session",
    )
    _expect(
        prefer_listing("2026-11-26", "2026-10-26", "2026-11-26") == "2026-11-26",
        "a truncated daily file must not replace the on-screen date",
    )
    _expect(
        coverage_notes(["ANT"], {"ANT": [None, None, 97, 119]}, ["2026-11-04", "2026-11-05", "2026-11-19", "2026-12-03"], "1M")
        == "ANT not in the 1M average: listed Nov 19, 2026",
        "coverage note",
    )
    _expect(
        coverage_notes(["ANT"], {"ANT": [97, 119]}, ["2026-11-19", "2026-12-03"], "1M") == "",
        "a covered name should stay quiet",
    )
    _expect(count_covering(["NVDA", "ANT"], {"NVDA": [1, 2], "ANT": [None, 2]}) == 1, "count covering")

    data = _fixture()
    one_m = build_view(data, "1M", "combined")
    one_m_ind = build_view(data, "1M", "individual")
    one_y = build_view(data, "1Y", "combined")
    headline_1m = f"AI stack +10.0% vs indexes +2.0% over 1M {MID} spread +8.0 pts"
    headline_1y = f"AI stack +50.0% vs indexes +10.0% over 1Y {MID} spread +40.0 pts"
    _expect(one_m["headline"] == headline_1m, f"1M headline {one_m['headline']}")
    _expect(one_m_ind["headline"] == headline_1m, "individual headline drifted from the combined numbers")
    _expect(one_m["title"] == one_m["headline"] == one_m["alt"], "alt text is not the headline")
    ant_window = data["daily"]["series"]["ANT"][-21:]
    ant_dates = data["daily"]["dates"][-21:]
    ant_listed = next(ant_dates[i] for i, v in enumerate(ant_window) if is_num(v) and v != 0)
    ant_note = f"ANT not in the 1M average: listed {fmt_month_day(ant_listed, True)}"
    _expect(one_m["member_count"] == 6, f"1M counted {one_m['member_count']} names")
    _expect(one_m["exclusion_note"] == ant_note, one_m["exclusion_note"])
    _expect(ant_note in one_m["description"] and ant_note not in one_m["alt"], "note belongs in the description, not the alt")
    _expect(one_m_ind["exclusion_note"] == ant_note, "individual card headline dropped the exclusion")
    late = json.loads(json.dumps(data))
    late["daily"]["series"]["ANT"] = [None] * (len(late["daily"]["dates"]) - 6) + _walk(6, 100, 180)
    late_view = build_view(late, "1M", "combined")
    _expect(late_view["headline"] == headline_1m, f"late listing moved the 1M stack: {late_view['headline']}")
    _expect(late_view["member_count"] == 6, "late listing was counted")
    covered = json.loads(json.dumps(data))
    covered_n = len(covered["daily"]["dates"])
    covered["daily"]["series"]["ANT"] = [None] * (covered_n - 21) + _walk(21, 100, 150)
    # Daily and weekly first prints are not the same week in this edit, so the
    # on-screen daily bar is the listing and ANT now covers the whole 1M window.
    covered["weekly"]["series"]["ANT"] = [None] * len(covered["weekly"]["dates"])
    covered_view = build_view(covered, "1M", "combined")
    covered_headline = f"AI stack +15.7% vs indexes +2.0% over 1M {MID} spread +13.7 pts"
    _expect(covered_view["headline"] == covered_headline, covered_view["headline"])
    _expect(covered_view["member_count"] == 7 and covered_view["exclusion_note"] == "", "covered listing was left out")
    _expect(one_y["headline"] == headline_1y, f"1Y headline {one_y['headline']}")
    _expect(len(one_m["dates"]) == 21, f"1M drew {len(one_m['dates'])} bars")
    _expect(one_m["dates"][0] == data["daily"]["dates"][-21], "1M did not use the daily window")
    # asof None is the old slice: the last `win` bars, at least two.
    daily_dates = data["daily"]["dates"]
    win_1m = window_points("1M", True)
    i0, i1 = window_bounds(len(daily_dates), win_1m, end_index(daily_dates, None))
    _expect(i0 == max(0, len(daily_dates) - win_1m) and i1 == len(daily_dates), "latest bounds drifted")
    older = daily_dates[-8]
    older_view = build_view(data, "1M", "combined", asof=older)
    _expect(older_view["dates"][-1] == older, f"asof did not end on {older}")
    _expect(older_view["dates"][0] == daily_dates[-8 - (win_1m - 1)], "asof window did not walk back")
    _expect(older_view["headline"] != one_m["headline"], "an earlier 1M window reused the latest headline")
    day_after = (datetime.date.fromisoformat(daily_dates[-1]) + datetime.timedelta(days=1)).isoformat()
    _expect(day_after not in daily_dates, "fixture's next day is unexpectedly a bar")
    snapped = build_view(data, "1M", "combined", asof=day_after)
    _expect(snapped["dates"][-1] == daily_dates[-1] and snapped["headline"] == one_m["headline"], "day after the last bar should snap to it")
    ancient = build_view(data, "1M", "combined", asof="1999-01-01")
    _expect(ancient["dates"][-1] == daily_dates[win_1m - 1] and len(ancient["dates"]) == win_1m, "a date before the series should use the earliest full window")
    partial_i = 10
    partial = build_view(data, "1M", "combined", asof=daily_dates[partial_i])
    _expect(partial["dates"][-1] == daily_dates[partial_i] and partial["dates"][0] == daily_dates[0], "a short asof should keep the partial window")

    # ANT joins the 1M average only once the window starts on or after its first close.
    flip_n = 80
    flip_dates = _weekdays(datetime.date(2026, 12, 3), flip_n)
    list_at = flip_n - 40
    slope = _walk(flip_n, 100, 180)
    flip_companies = {tk: list(slope) for tk, _ in COMPANIES if tk != "ANT"}
    flip_companies["ANT"] = [None] * list_at + _walk(flip_n - list_at, 50, 220)
    flip_benches = {tk: _walk(flip_n, 1000, 1100) for tk, *_ in BENCHES}
    flip = {
        "daily": {"dates": flip_dates, "series": flip_companies, "benches": flip_benches},
        "weekly": {"dates": flip_dates[-12:], "series": {tk: slope[-12:] for tk, _ in COMPANIES}, "benches": {tk: flip_benches[tk][-12:] for tk, *_ in BENCHES}},
    }
    flip_latest = build_view(flip, "1M", "combined")
    _expect(flip_latest["member_count"] == 7 and flip_latest["exclusion_note"] == "", "ANT should cover the latest 1M window in the flip fixture")
    flip_end = list_at + 5
    flip_early = build_view(flip, "1M", "combined", asof=flip_dates[flip_end])
    _expect(flip_early["dates"][-1] == flip_dates[flip_end], "flip asof end")
    _expect(flip_early["member_count"] == 6 and flip_early["exclusion_note"].startswith("ANT not in the 1M average: listed "), flip_early["exclusion_note"])
    _expect(flip_early["headline"] != flip_latest["headline"], "including ANT should change the 1M headline")

    history = recent_trading_days(data, HISTORY_DAYS)
    _expect(history and history[-1] == daily_dates[-1], "history should end on the latest bar")
    history_start = (datetime.date.fromisoformat(history[-1]) - datetime.timedelta(days=HISTORY_DAYS - 1)).isoformat()
    _expect(all(history_start <= day <= history[-1] for day in history), "history left the 30-day window")
    _expect(len(history) < len(set(daily_dates) | set(data["weekly"]["dates"])), "30 calendar days should not be the whole fixture")
    _expect(recent_trading_days(data, 0) == [], "history_days 0 should bake no dated stubs")
    _expect(data["weekly"]["dates"][-1] in history, "the latest weekly Monday in the window should be a trading day")
    _expect(one_m["daily"] is True and one_y["daily"] is False, "1Y should be weekly and 1M daily")
    _expect(len(one_y["dates"]) == 52, f"1Y drew {len(one_y['dates'])} bars")
    _expect(one_y["dates"][0] == data["weekly"]["dates"][-52], "1Y did not use the weekly window")
    _expect("vs S&P" not in one_m_ind["title"], "individual card went back to a single-name S&P headline")
    _expect(one_m["title"].startswith("AI stack "), one_m["title"])
    _expect(all(len(build_view(data, r, a)["title"]) <= 70 for r in RANGES for a in AGGS), "title over 70")
    _expect(all(len(build_view(data, r, a)["description"]) <= 200 for r in RANGES for a in AGGS), "description over 200")

    six_m = build_view(data, "6M", "combined")
    _expect(len(six_m["dates"]) == len(data["daily"]["dates"]), "6M should consume the short daily fixture")
    _expect(six_m["headline"] != headline_1m, "6M window collapsed to 1M")
    ten = build_view(data, "10Y", "individual")
    _expect(len(ten["dates"]) == len(data["weekly"]["dates"]), "10Y should use the weekly fixture")
    _expect("over 10Y" in ten["headline"] and ten["headline"] != one_y["headline"], ten["headline"])

    combined_keys = [ln["key"] for ln in one_m["lines"]]
    _expect(combined_keys == ["BMK", "AI stack"], f"combined lines {combined_keys}")
    bmk, stack = one_m["lines"]
    _expect(bmk["color"] == BMK_COLOR and bmk["dash"] == BMK_DASH, "indexes line style drifted")
    _expect(stack["color"] == GOLD and stack["dash"] is None, "AI stack line should be solid gold")
    _expect(abs(stack["indexed"][0] - 100) < 1e-6, "combined AI stack is not indexed to 100")
    _expect(abs(bmk["indexed"][0] - 100) < 1e-6, "combined indexes line is not indexed to 100")
    ind_keys = [ln["key"] for ln in one_m_ind["lines"]]
    _expect(ind_keys == ["SPX", "DJIA", "NDX", "NVDA", "AMD", "MU", "TSM", "AVGO", "GOOGL", "ANT"], ind_keys)
    ant = one_m_ind["lines"][-1]
    _expect(ant["key"] == "ANT" and ant["indexed"][0] is None and any(is_num(v) for v in ant["indexed"]), "ANT short series")
    _expect(ant.get("listed") == ant_listed, f"individual marker date {ant.get('listed')}")
    _expect(all("listed" not in ln for ln in one_m["lines"]), "combined card should not mark a listing on the average")
    _expect(all(ln["dash"] for ln in one_m_ind["lines"][:3]), "benchmarks should stay dashed")
    _expect(all(ln["dash"] is None for ln in one_m_ind["lines"][3:]), "stocks should stay solid")

    # No daily series: 1M uses four weekly bars, not the daily +10% window.
    weekly_only = {"weekly": data["weekly"]}
    fallback = build_view(weekly_only, "1M", "combined")
    _expect(len(fallback["dates"]) == 4, f"weekly 1M fallback drew {len(fallback['dates'])}")
    _expect(fallback["headline"] != headline_1m, "weekly fallback reused the daily headline")
    _expect(fallback["member_count"] == 7 and fallback["exclusion_note"] == "", "a window ANT covers should count ANT")
    _expect(one_y["member_count"] == 6 and one_y["exclusion_note"].startswith("ANT not in the 1Y average: listed "), one_y["exclusion_note"])

    page = (Path(__file__).resolve().parent / "index.html").read_text(encoding="utf-8")
    block = re.search(r"const UNIVERSE=\[(.*?)\];", page, re.S)
    _expect(block, "index.html has no UNIVERSE")
    page_tickers = re.findall(r'tk:"([A-Z]+)"', block.group(1))
    _expect(page_tickers == [tk for tk, _ in COMPANIES], f"universe order {page_tickers}")
    page_colors = {
        tk: color.lower()
        for tk, color in re.findall(r'tk:"([A-Z]+)"[^}]*?color:"(#[0-9a-fA-F]{6})"', block.group(1))
    }
    for tk, rgb in COMPANIES:
        hex_color = "#{:02x}{:02x}{:02x}".format(*rgb)
        _expect(page_colors.get(tk) == hex_color, f"{tk} color {hex_color} != page {page_colors.get(tk)}")
    bench_block = re.search(r"const BENCHES=\[(.*?)\];", page, re.S)
    _expect(bench_block, "index.html has no BENCHES")
    page_benches = re.findall(
        r'tk:"([A-Z]+)"[^}]*?color:"(#[0-9a-fA-F]{6})"[^}]*?dash:"([^"]*)"',
        bench_block.group(1),
    )
    card_benches = [
        (tk, "#{:02x}{:02x}{:02x}".format(*rgb), " ".join(str(n) for n in dash))
        for tk, _label, rgb, dash in BENCHES
    ]
    _expect([(tk, color.lower(), dash) for tk, color, dash in page_benches] == card_benches, "benchmark style drifted")
    _expect('CMP:{label:"Companies"' in page and 'color:"#e8b84b"' in page, "page combined line is not gold")
    _expect('BMK:{label:"S&P + Dow + Nasdaq"' in page and 'dash:"8 6"' in page, "page indexes dash drifted")
    _expect('perMonth=state.realRes==="daily"?21:4.33' in page, "page window formula changed")
    _expect("Math.round(months*perMonth)" in page, "page window formula changed")
    _expect('let s="AI stack "+fmtTenths(fig.stack,"%")+" vs indexes "+fmtTenths(fig.indexes,"%")+" over "+horizonPhrase();' in page, "page headline format changed")
    _expect("a.length>1&&coversWindow(a)" in page, "page compositeIndex does not apply coverage")
    _expect('not in the "+rangeKey+" average: listed ' in page, "page exclusion note format changed")
    _expect("function preferListing(" in page and "function coversWindow(" in page, "page lost the coverage helpers")
    _js_coverage_test(page)
    _expect('s+=" · spread "+fmtTenths(fig.spread," pts");' in page, "page spread format changed")
    _expect("<h1>AI Market <em>Pull</em></h1>" in page, "page heading is not AI Market Pull")
    _expect('property="og:site_name" content="AI Market Pull"' in page, "og:site_name is not AI Market Pull")
    _expect("The Index Lab" not in page and "TICKERSCOPE" not in page and "· TickerScope" not in page, "old brand is still user-facing")
    _expect('range:"3M"' in page, "default range is not 3M")
    _expect('data-range="3M" class="on"' in page, "3M is not the selected horizon")
    _expect('data-range="1M" class="on"' not in page, "1M is still the selected horizon")
    _expect("og-3M-combined.png" in page, "root og image is not the 3M combined card")
    _expect("og-1M-combined.png" not in page, "root og image is still the 1M card")
    _expect('add("range", state.range);' in page, "horizon must stay in the query, including 3M")
    _expect('name="twitter:card" content="summary_large_image"' in page, "twitter card type missing on the page")
    _expect("function shareUrl()" in page, "share buttons should build a stub URL")
    _expect('path+"s/"+day+"/"+state.range+"-"+aggName+"/"' in page, "share URL is not /s/<date>/<range>-<agg>/")
    _expect("function cardIsExact()" in page, "share note lost the exact-card check")
    _expect('key==="range"||key==="agg"' in page, "share URL must leave range and agg to the stub path")
    _expect('id="scrubber"' in page and 'id="scrubReset"' in page, "the as-of scrubber is missing")
    _expect('q.get("asof")' in page, "the page does not read asof")
    _expect(f"const CARD_RETENTION_DAYS={RETENTION_DAYS}" in page, "page retention window drifted from render_card.py")
    _expect('const CARD_ARCHIVE_START=""' in page, "archive start should be stamped at deploy, not committed")
    _expect("CARD_HISTORY_DAYS" not in page, "page still tells shares that cards expire after 30 days")
    _expect("no frozen share card" in page, "share note still describes the 30-day bake")
    legacy = re.search(r"const LEGACY_VIEW_KEYS=\[(.*?)\]", page)
    _expect(legacy and "asof" not in legacy.group(1), "asof must not turn a bare link into the legacy individual view")

    brand_w = text_width(font("mono", 13), BRAND) + BRAND_TRACKING * (len(BRAND) - 1)
    date_w = text_width(font("mono", 13), as_of_label(one_m["as_of"]))
    _expect(MARGIN + brand_w + 24 + date_w <= W - MARGIN, "wordmark collides with the date")
    _expect(text_width(font("italic", 16), TAGLINE) <= W - MARGIN * 2, "subtitle does not fit")
    laid = headline_layout(one_m)
    line_w = sum(text_width(laid["font"], text) for text, _fill in laid["line1"])
    _expect(line_w <= laid["max_w"], "headline does not fit the card")

    image = draw_card(one_m)
    _expect(image.size == (W, H), f"size {image.size}")
    truecolor = _png_truecolor(image)
    blob = png_bytes(image)
    _expect(blob[:8] == b"\x89PNG\r\n\x1a\n", "output is not a PNG")
    width = int.from_bytes(blob[16:20], "big")
    height = int.from_bytes(blob[20:24], "big")
    _expect((width, height) == (W, H), f"PNG IHDR is {width}x{height}")
    _expect(len(blob) < len(truecolor) * 0.6, f"card compression is weak: {len(truecolor)} → {len(blob)}")
    other = png_bytes(draw_card(one_m_ind))
    _expect(other != blob, "individual card matched the combined card")

    sample = """<!doctype html><title>AI Market Pull</title>
<meta name="description" content="placeholder">
<meta property="og:title" content="placeholder">
<meta property="og:description" content="placeholder">
<meta property="og:image" content="https://example.test/og.png">
<meta property="og:image:secure_url" content="https://example.test/og.png">
<meta property="og:image:alt" content="placeholder">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="placeholder">
<meta name="twitter:description" content="placeholder">
<meta name="twitter:image" content="https://example.test/og.png">
<meta name="twitter:image:alt" content="placeholder">
"""
    url = f"{SITE}/og-1M-combined-{'abc123def4'}.png"
    stamped = stamp_html(sample, one_m["title"], one_m["description"], one_m["alt"], url)
    _expect(url in stamped, "absolute image URL was not written")
    _expect("placeholder" not in stamped and "example.test" not in stamped, "stamp left a placeholder behind")
    _expect(stamped.count('content="summary_large_image"') == 1, "twitter card type changed")
    _expect("S&amp;P" in stamped, "ampersand was not escaped")

    with tempfile.TemporaryDirectory() as tmp:
        site = Path(tmp)
        html_path = site / "index.html"
        html_path.write_text(page, encoding="utf-8")
        models, images = write_site(data, site, html_path, SITE, history_days=2)
        root = html_path.read_text(encoding="utf-8")
        default_url = images[(DEFAULT_RANGE, DEFAULT_AGG)]
        _expect(default_url in root, "root card is not the 3M combined image")
        _expect("og-3M-combined-" in default_url, "default image is not 3M combined")
        _expect(html.escape(models[("3M", "combined")]["alt"], quote=True) in root, "root alt is not the 3M headline")
        _expect(images[("1M", "combined")] not in root, "root still points at the 1M combined image")
        _expect("example.test" not in root and "og.png\"" not in root, "root still points at the placeholder image")
        for range_key in RANGES:
            for agg in AGGS:
                stub_path = site / "s" / f"{range_key}-{agg}" / "index.html"
                _expect(stub_path.is_file(), f"missing stub {stub_path}")
                stub = stub_path.read_text(encoding="utf-8")
                model = models[(range_key, agg)]
                image_url = images[(range_key, agg)]
                _expect(f'content="summary_large_image"' in stub, f"{range_key} {agg} twitter card")
                _expect(f'property="og:image" content="{image_url}"' in stub, f"{range_key} {agg} og:image")
                _expect(f'property="og:image:alt" content="{html.escape(model["alt"], quote=True)}"' in stub, "alt is not the headline")
                _expect(model["alt"] == model["headline"], "alt drifted from the headline")
                _expect(f'property="og:url" content="{SITE}/s/{range_key}-{agg}/"' in stub, "og:url must be the stub, not the chart")
                _expect(f'http-equiv="refresh" content="0;url=../../?range={range_key}&amp;agg={agg}"' in stub, "meta refresh")
                _expect('if (key === "range" || key === "agg") return;' in stub, "redirect must keep the stub's range and agg")
                _expect("dest.set(key, value);" in stub, "redirect dropped extra params")
                _expect("location.replace(target);" in stub, "missing script redirect")
                _expect(image_url.startswith("https://"), image_url)
                _expect((site / image_url.rsplit("/", 1)[-1]).is_file(), f"missing {image_url}")
        stub_6m = (site / "s" / "6M-combined" / "index.html").read_text(encoding="utf-8")
        _expect(images[("6M", "combined")] in stub_6m, "6M stub image")
        _expect(images[("1M", "combined")] not in stub_6m, "6M stub reused the 1M card")
        _expect(images[("1M", "combined")] != images[("1M", "individual")], "combined and individual shared one file")

        baked_days = recent_trading_days(data, 2)
        _expect(len(baked_days) >= 2, f"expected two trading days, got {baked_days}")
        for day in baked_days:
            for range_key in RANGES:
                for agg in AGGS:
                    stub_path = site / "s" / day / f"{range_key}-{agg}" / "index.html"
                    _expect(stub_path.is_file(), f"missing dated stub {stub_path}")
                    model = build_view(data, range_key, agg, asof=day)
                    stub = stub_path.read_text(encoding="utf-8")
                    image_url = re.search(r'property="og:image" content="([^"]+)"', stub).group(1)
                    _expect(html.escape(model["alt"], quote=True) in stub, f"{day} {range_key} {agg} alt drifted from the as-of headline")
                    _expect(model["alt"] == model["headline"], "dated alt drifted from the headline")
                    _expect(f'property="og:url" content="{SITE}/s/{day}/{range_key}-{agg}/"' in stub, "dated og:url")
                    _expect(f'http-equiv="refresh" content="0;url=../../../?range={range_key}&amp;agg={agg}&amp;asof={day}"' in stub, "dated refresh")
                    _expect('if (key === "range" || key === "agg" || key === "asof") return;' in stub, "dated stub must keep its own asof")
                    _expect("location.replace(target);" in stub, "dated stub missing redirect")
                    _expect((site / image_url.rsplit("/", 1)[-1]).is_file(), f"missing dated card {image_url}")
        latest_day = baked_days[-1]
        latest_stub = (site / "s" / latest_day / "1M-combined" / "index.html").read_text(encoding="utf-8")
        _expect(images[("1M", "combined")] in latest_stub, "the latest dated stub should reuse the undated card")
        older_day = baked_days[0]
        older_stub = (site / "s" / older_day / "1M-combined" / "index.html").read_text(encoding="utf-8")
        _expect(images[("1M", "combined")] not in older_stub, "an earlier day reused the latest 1M card")

        neutral_files = list(site.glob("og-neutral-*.png"))
        _expect(len(neutral_files) == 1, f"neutral card files: {neutral_files}")
        neutral = Image.open(neutral_files[0])
        _expect(neutral.size == (W, H), f"neutral size {neutral.size}")
        fallback = (site / "404.html").read_text(encoding="utf-8")
        neutral_url = f"{SITE}/{neutral_files[0].name}"
        _expect(f'property="og:image" content="{neutral_url}"' in fallback, "404 does not point at the neutral card")
        _expect('name="twitter:card" content="summary_large_image"' in fallback, "404 twitter card")
        for key in ("og:title", "og:description", "og:image:alt", "twitter:title", "twitter:description", "twitter:image:alt"):
            got = re.search(r'(?:property|name)="' + re.escape(key) + r'" content="([^"]*)"', fallback)
            _expect(got, f"404 missing {key}")
            text = html.unescape(got.group(1))
            _expect("%" not in text and not re.search(r"\d", text), f"404 {key} has a number: {text}")
        _expect("location.replace(target);" in fallback, "404 does not redirect")
        _expect('dest.set(key, value);' in fallback, "404 dropped passthrough params")
        _expect("&asof=" in fallback, "404 redirect dropped asof")
        _expect(not re.search(r'http-equiv="refresh"', fallback), "404 meta refresh would send X to the latest card")

    print("self-test ok")
    print(f"  fixture 1M: {one_m['headline']}")
    print(f"  fixture 1Y: {one_y['headline']}")


def main():
    parser = argparse.ArgumentParser(description="Render AI Market Pull share cards, one per view.")
    parser.add_argument("--data", default="data.json")
    parser.add_argument("--site", help="Directory with index.html. Cards, stubs, and 404.html are written here.")
    parser.add_argument("--html", help="Root page to stamp. Defaults to <site>/index.html.")
    parser.add_argument("--origin", default=SITE)
    parser.add_argument("--history-days", type=int, default=HISTORY_DAYS,
                        help="Dated stubs for every trading day in this many calendar days, ending on the latest bar. 0 keeps only the undated latest stubs.")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    if not args.site:
        sys.exit("pass --site DIR, the directory that contains index.html")
    site = Path(args.site)
    html_path = Path(args.html) if args.html else site / "index.html"
    data = json.loads(Path(args.data).read_text(encoding="utf-8"))
    write_site(data, site, html_path, args.origin, history_days=args.history_days)


if __name__ == "__main__":
    main()

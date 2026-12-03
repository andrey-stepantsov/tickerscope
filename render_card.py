#!/usr/bin/env python3
"""Draw one AI Market Pull share card per horizon and aggregation.

Static Pages cannot paint a different image per query string, and X reads
Open Graph tags from the HTML it fetches, ignoring the query. This script
renders twelve cards — 1M, 3M, 6M, 1Y, 3Y, 10Y, each combined and individual —
and a small stub page per view. The stub carries that view's image and
headline, then sends people to the chart with the matching range and agg.
Extra query params (a ticker subset, benchmarks, candles, scale) are kept.

The combined card is the page's combined chart: the equal-weight AI stack
(solid gold) against the equal-weight S&P 500, Dow, and Nasdaq-100 (dashed),
indexed to 100. The individual card draws every stock and every benchmark.
Both headlines are the page's pull line, the two combined numbers over that
horizon, not a single-stock leader.

The price fetcher stays stdlib-only. A PNG needs a rasterizer, and Pillow is
the small option: one wheel with libpng and FreeType, no apt packages.

Usage:
    python3 render_card.py --self-test
    python3 render_card.py --data data.json --site _site
"""
import argparse
import datetime
import hashlib
import html
import io
import json
import math
import re
import sys
import tempfile
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

SITE = "https://andrey-stepantsov.github.io/tickerscope"
W, H = 1200, 628
SCALE = 3  # draw large, downsample for smooth lines and type

RANGES = ("1M", "3M", "6M", "1Y", "3Y", "10Y")
AGGS = ("combined", "individual")
DEFAULT_RANGE = "1M"
DEFAULT_AGG = "combined"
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


def composite_index(arrays):
    """Equal-weight of each series indexed to its own first valid close.

    Same loop as compositeIndex on the page. A name that lists after the
    window starts rebases at its first close, so it does not pull the basket
    before it exists.
    """
    arrays = [a for a in arrays if isinstance(a, list) and len(a) > 1]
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


def window_view(data, range_key):
    pack, daily = resolve_pack(data, range_key)
    dates = pack["dates"]
    win = window_points(range_key, daily)
    i0 = max(0, len(dates) - win)
    if len(dates) - i0 < 2:
        i0 = max(0, len(dates) - 2)
    n = len(dates) - i0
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
        "dates": dates[i0:i0 + n],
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


def card_copy(headline, agg, as_of):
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
    description = f"{headline}. {detail}"
    if len(description) > 200:
        room = 200 - len(headline) - 2
        if room < 16:
            description = (headline[:199].rstrip() + "…") if len(headline) > 200 else headline
        else:
            description = f"{headline}. {detail[:room - 1].rstrip()}…"
    # Alt text is the headline itself, so the image description matches the page.
    return title, description, headline


def _line(key, label, color, dash, width, raw):
    change = pct_change(raw)
    t = tenths(change)
    return {
        "key": key,
        "label": label,
        "color": color,
        "dash": dash,
        "width": width,
        "indexed": idx100(raw),
        "tenths": t,
        "pct": fmt_tenths(t, "%"),
    }


def build_view(data, range_key, agg):
    if range_key not in RANGE_MONTHS:
        sys.exit(f"unknown range {range_key}")
    if agg not in AGGS:
        sys.exit(f"unknown agg {agg}")
    window = window_view(data, range_key)
    dates = window["dates"]
    if len(dates) < 2 or not window["companies"]:
        sys.exit(f"not enough data to draw {range_key} {agg}")
    stack_raw = composite_index([window["companies"][tk] for tk, _ in COMPANIES if tk in window["companies"]])
    bench_raw = composite_index([window["benches"][tk] for tk, *_ in BENCHES if tk in window["benches"]])
    stack = tenths(pct_change(stack_raw))
    indexes = tenths(pct_change(bench_raw))
    spread = None if stack is None or indexes is None else stack - indexes
    as_of = human_date(dates[-1])
    headline = pull_sentence(stack, indexes, spread, range_key)
    title, description, alt = card_copy(headline, agg, as_of)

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
                lines.append(_line(tk, tk, color, None, 2.3, raw))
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
    cap = "INDEXED TO 100"
    draw.text((px(card[0] + 22), px(card_top + 16)), cap, font=caption, fill=FAINT, anchor="lt")
    view_label = ("COMBINED" if model["agg"] == "combined" else "INDIVIDUAL") + "  " + MID + "  " + model["range"]
    draw.text((px(card[2] - 22), px(card_top + 16)), view_label, font=caption, fill=FAINT, anchor="rt")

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
    plot_t = card_top + 46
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

    for i, ln in enumerate(model["lines"]):
        runs = _polyline(indexed[i], x_of, y_of)
        _stroke(draw, runs, ln["color"], ln["width"] * SCALE, ln["dash"])
        if runs and model["agg"] == "combined":
            ex, ey = runs[-1][-1]
            r = px(4.2 if ln["dash"] is None else 3.4)
            draw.ellipse((px(ex) - r, px(ey) - r, px(ex) + r, px(ey) + r), fill=ln["color"])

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


def png_bytes(image):
    buf = io.BytesIO()
    image.save(buf, "PNG", optimize=True)
    return buf.getvalue()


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


def stub_html(model, image_url):
    """A share page X can read, which sends a person on to the chart."""
    range_key = model["range"]
    agg = model["agg"]
    dest = f"range={range_key}&agg={agg}"
    # Resolved against the stub directory (trailing slash or index.html).
    # The script below also handles a URL that lost the trailing slash.
    refresh = "../../?" + dest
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
<meta property="og:url" content="{e(SITE)}/s/{range_key}-{agg}/" />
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
    if (key === "range" || key === "agg") return;
    dest.set(key, value);
  }});
  var path = location.pathname.replace(/\\/index\\.html$/i, "/");
  var root = path.replace(/\\/s\\/[^/]+\\/?$/, "/");
  if (root === path) root = "../../";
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


def _image_name(range_key, agg, blob):
    digest = hashlib.sha256(blob).hexdigest()[:10]
    return f"og-{range_key}-{agg}-{digest}.png"


def write_site(data, site, html_path, origin):
    origin = origin.rstrip("/")
    site = Path(site)
    site.mkdir(parents=True, exist_ok=True)
    for stale in site.glob("og-*.png"):
        stale.unlink()
    models = {}
    images = {}
    for range_key in RANGES:
        for agg in AGGS:
            model = build_view(data, range_key, agg)
            image = draw_card(model)
            if image.size != (W, H):
                sys.exit(f"{range_key} {agg} card is {image.size}, expected {(W, H)}")
            blob = png_bytes(image)
            name = _image_name(range_key, agg, blob)
            (site / name).write_bytes(blob)
            image_url = f"{origin}/{name}"
            stub_dir = site / "s" / f"{range_key}-{agg}"
            stub_dir.mkdir(parents=True, exist_ok=True)
            # og:url in the stub uses the public origin; image URL uses `origin`
            # so a local preview can still point at a chosen host.
            page = stub_html(model, image_url)
            if origin != SITE:
                page = page.replace(f"{SITE}/s/{range_key}-{agg}/", f"{origin}/s/{range_key}-{agg}/")
            (stub_dir / "index.html").write_text(page, encoding="utf-8")
            models[(range_key, agg)] = model
            images[(range_key, agg)] = image_url
            print(f"{range_key} {agg}: {model['headline']}")
            print(f"  {image_url}")
    default = models[(DEFAULT_RANGE, DEFAULT_AGG)]
    default_url = images[(DEFAULT_RANGE, DEFAULT_AGG)]
    if html_path:
        path = Path(html_path)
        if not path.is_file():
            sys.exit(f"missing {path} to stamp")
        stamped = stamp_html(path.read_text(encoding="utf-8"), default["title"], default["description"], default["alt"], default_url)
        path.write_text(stamped, encoding="utf-8")
        print(f"stamped {path} with {DEFAULT_RANGE} {DEFAULT_AGG}")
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

    # A later listing rebases at its own first close and does not move the start.
    mixed = composite_index([[100, 110, 120], [None, 50, 60]])
    _expect(mixed == [100, 105, 120], f"composite {mixed}")
    _expect(idx100(mixed)[0] == 100, "composite chart does not start at 100")

    data = _fixture()
    one_m = build_view(data, "1M", "combined")
    one_m_ind = build_view(data, "1M", "individual")
    one_y = build_view(data, "1Y", "combined")
    headline_1m = f"AI stack +10.0% vs indexes +2.0% over 1M {MID} spread +8.0 pts"
    headline_1y = f"AI stack +50.0% vs indexes +10.0% over 1Y {MID} spread +40.0 pts"
    _expect(one_m["headline"] == headline_1m, f"1M headline {one_m['headline']}")
    _expect(one_m_ind["headline"] == headline_1m, "individual headline drifted from the combined numbers")
    _expect(one_m["title"] == one_m["headline"] == one_m["alt"], "alt text is not the headline")
    _expect(one_y["headline"] == headline_1y, f"1Y headline {one_y['headline']}")
    _expect(len(one_m["dates"]) == 21, f"1M drew {len(one_m['dates'])} bars")
    _expect(one_m["dates"][0] == data["daily"]["dates"][-21], "1M did not use the daily window")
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
    _expect(all(ln["dash"] for ln in one_m_ind["lines"][:3]), "benchmarks should stay dashed")
    _expect(all(ln["dash"] is None for ln in one_m_ind["lines"][3:]), "stocks should stay solid")

    # No daily series: 1M uses four weekly bars, not the daily +10% window.
    weekly_only = {"weekly": data["weekly"]}
    fallback = build_view(weekly_only, "1M", "combined")
    _expect(len(fallback["dates"]) == 4, f"weekly 1M fallback drew {len(fallback['dates'])}")
    _expect(fallback["headline"] != headline_1m, "weekly fallback reused the daily headline")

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
    _expect('s+=" · spread "+fmtTenths(fig.spread," pts");' in page, "page spread format changed")
    _expect("<h1>AI Market <em>Pull</em></h1>" in page, "page heading is not AI Market Pull")
    _expect('property="og:site_name" content="AI Market Pull"' in page, "og:site_name is not AI Market Pull")
    _expect("The Index Lab" not in page and "TICKERSCOPE" not in page and "· TickerScope" not in page, "old brand is still user-facing")
    _expect('name="twitter:card" content="summary_large_image"' in page, "twitter card type missing on the page")
    _expect("function shareUrl()" in page, "share buttons should build a stub URL")
    _expect('path+"s/"+state.range+"-"+aggName+"/"' in page, "share URL is not /s/<range>-<agg>/")
    _expect("function cardIsExact()" in page, "share note lost the exact-card check")
    _expect('key==="range"||key==="agg"' in page, "share URL must leave range and agg to the stub path")

    brand_w = text_width(font("mono", 13), BRAND) + BRAND_TRACKING * (len(BRAND) - 1)
    date_w = text_width(font("mono", 13), as_of_label(one_m["as_of"]))
    _expect(MARGIN + brand_w + 24 + date_w <= W - MARGIN, "wordmark collides with the date")
    _expect(text_width(font("italic", 16), TAGLINE) <= W - MARGIN * 2, "subtitle does not fit")
    laid = headline_layout(one_m)
    line_w = sum(text_width(laid["font"], text) for text, _fill in laid["line1"])
    _expect(line_w <= laid["max_w"], "headline does not fit the card")

    image = draw_card(one_m)
    _expect(image.size == (W, H), f"size {image.size}")
    blob = png_bytes(image)
    _expect(blob[:8] == b"\x89PNG\r\n\x1a\n", "output is not a PNG")
    width = int.from_bytes(blob[16:20], "big")
    height = int.from_bytes(blob[20:24], "big")
    _expect((width, height) == (W, H), f"PNG IHDR is {width}x{height}")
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
        models, images = write_site(data, site, html_path, SITE)
        root = html_path.read_text(encoding="utf-8")
        default_url = images[(DEFAULT_RANGE, DEFAULT_AGG)]
        _expect(default_url in root, "root card is not the 1M combined image")
        _expect(html.escape(models[("1M", "combined")]["alt"], quote=True) in root, "root alt is not the 1M headline")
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

    print("self-test ok")
    print(f"  fixture 1M: {one_m['headline']}")
    print(f"  fixture 1Y: {one_y['headline']}")


def main():
    parser = argparse.ArgumentParser(description="Render AI Market Pull share cards, one per view.")
    parser.add_argument("--data", default="data.json")
    parser.add_argument("--site", help="Directory with index.html. Cards and /s/<range>-<agg>/ stubs are written here.")
    parser.add_argument("--html", help="Root page to stamp. Defaults to <site>/index.html.")
    parser.add_argument("--origin", default=SITE)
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
    write_site(data, site, html_path, args.origin)


if __name__ == "__main__":
    main()

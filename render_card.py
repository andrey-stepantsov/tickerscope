#!/usr/bin/env python3
"""Draw the AI Market Pull share card and stamp Open Graph / X tags.

The price fetcher stays stdlib-only. A PNG needs a rasterizer, and Pillow is
the small option: one wheel with libpng and FreeType, no apt packages, no
browser. CI installs it only for this script.

The card is the general past-year chart, indexed to 100, in the same colors
as the page. Static GitHub Pages cannot draw a different image for each
shared view, so every link unfurls this daily card. The published image is
named og-<hash>.png from the pixels, so a new chart is a new URL even when a
cache ignores query strings.

Usage:
    python3 render_card.py --self-test
    python3 render_card.py --data data.json --out og.png --html _site/index.html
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
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

SITE = "https://andrey-stepantsov.github.io/tickerscope"
W, H = 1200, 628
SCALE = 3  # draw large, downsample for smooth lines and type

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

# Same order and colors as the UNIVERSE list in index.html.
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
FONT_DIR = Path(__file__).resolve().parent / "assets" / "fonts"
FONTS = {
    "sans": "IBMPlexSans-Regular.ttf",
    "sans-semibold": "IBMPlexSans-SemiBold.ttf",
    "mono": "IBMPlexMono-Medium.ttf",
    "display": "Fraunces-Black.ttf",
    "italic": "Fraunces-SemiBoldItalic.ttf",
}

# Tags whose content render_card.py replaces in the published HTML.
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


def fmt_pct(pct):
    """Signed one-decimal percent, matching JS (chg>=0?'+':'')+chg.toFixed(1)."""
    if pct is None or not is_num(pct):
        return None
    # Expand the IEEE value, then round half away from zero like toFixed.
    expanded = Decimal(format(float(pct), ".15f"))
    rounded = expanded.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    body = format(abs(rounded), ".1f")
    sign = "+" if pct >= 0 else "-"
    # toFixed keeps the minus on negative zero; the page prefix does not add another.
    if pct < 0 and body == "0.0":
        return "-0.0%"
    if pct >= 0:
        return "+" + body + "%"
    return "-" + body + "%"


def pct_change(values):
    """Same window return as the page legend: last finite / first non-zero finite."""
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


def index_100(values):
    base = None
    for v in values:
        if is_num(v) and v != 0:
            base = float(v)
            break
    if not base:
        return [100.0 if is_num(v) else None for v in values]
    return [None if not is_num(v) else float(v) / base * 100.0 for v in values]


def weekly_pack(data):
    weekly = data.get("weekly")
    if isinstance(weekly, dict) and weekly.get("dates") and weekly.get("series") and weekly.get("benches"):
        return weekly
    if data.get("dates") and data.get("series") and data.get("benches"):
        return data
    sys.exit("data.json has no weekly series")


def year_window(pack):
    """Last ~52 weekly bars: the page's 1Y window (round(12 * 4.33))."""
    win = max(2, round(12 * 4.33))
    dates = pack["dates"]
    i0 = max(0, len(dates) - win)
    return dates[i0:], i0


def slice_from(values, i0):
    if not isinstance(values, list):
        return []
    return values[i0:]


def series_map(pack, i0):
    out = []
    for tk, color in COMPANIES:
        raw = slice_from(pack.get("series", {}).get(tk), i0)
        if len(raw) > 1:
            out.append({"key": tk, "color": color, "raw": raw, "dash": None, "bench": False})
    for tk, _label, color, dash in BENCHES:
        raw = slice_from(pack.get("benches", {}).get(tk), i0)
        if len(raw) > 1:
            out.append({"key": tk, "color": color, "raw": raw, "dash": dash, "bench": True})
    return out


def human_date(iso):
    try:
        day = datetime.date.fromisoformat(iso[:10])
    except ValueError:
        return iso
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    return f"{day.day} {months[day.month - 1]} {day.year}"


def month_label(iso, with_year):
    day = datetime.date.fromisoformat(iso[:10])
    months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
    label = months[day.month - 1]
    if with_year:
        label += " '" + str(day.year)[2:]
    return label


def card_copy(leader, leader_pct, spx_pct, as_of):
    lp, sp = fmt_pct(leader_pct), fmt_pct(spx_pct)
    title = f"AI Market Pull · {leader} {lp} vs S&P {sp}"
    description = (
        f"{leader} {lp} versus the S&P 500 {sp} over the past year, through {as_of}. "
        "Seven stocks against the S&P 500, the Dow, and the Nasdaq-100."
    )
    alt = (
        f"AI Market Pull chart, indexed to 100, for the past year through {as_of}. "
        f"{leader} {lp} versus the S&P 500 {sp}. The Dow and the Nasdaq-100 are on the chart."
    )
    if len(title) > 70:
        title = title[:69].rstrip() + "…"
    if len(description) > 200:
        description = description[:199].rstrip() + "…"
    return title, description, alt


def build_model(data):
    pack = weekly_pack(data)
    dates, i0 = year_window(pack)
    rows = series_map(pack, i0)
    if len(dates) < 2 or not rows:
        sys.exit("not enough data to draw the card")
    returns = {row["key"]: pct_change(row["raw"]) for row in rows}
    leaders = [(returns[tk], tk) for tk, _ in COMPANIES if returns.get(tk) is not None]
    if not leaders:
        sys.exit("no company returns in the past-year window")
    leader = max(leaders)[1]
    as_of = human_date(dates[-1])
    title, description, alt = card_copy(leader, returns[leader], returns.get("SPX"), as_of)
    return {
        "dates": dates,
        "rows": rows,
        "returns": returns,
        "leader": leader,
        "as_of": as_of,
        "title": title,
        "description": description,
        "alt": alt,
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


def draw_card(model):
    im = Image.new("RGB", (px(W), px(H)), BG)
    im = _glow(im)
    draw = ImageDraw.Draw(im)
    draw.rectangle((0, 0, px(W), px(4)), fill=GOLD)

    display = font("display", 64)
    italic = font("italic", 16)
    sans = font("sans", 18)
    mono = font("mono", 13)
    mono_sm = font("mono", 12)
    axis_font = font("mono", 11)

    leader = model["leader"]
    leader_color = dict(COMPANIES)[leader]
    lp = fmt_pct(model["returns"][leader])
    sp = fmt_pct(model["returns"].get("SPX"))
    headline_ticker = leader
    headline_pct = " " + lp

    # Shrink the display line if a long ticker + percent would hit the date.
    size = 64
    while size > 40 and text_width(font("display", size), headline_ticker + headline_pct) > 820:
        size -= 2
    display = font("display", size)

    _tracked(draw, 48, 32, "AI MARKET PULL", mono, GOLD, 3.2)
    date_s = model["as_of"].upper()
    draw.text((px(W - 48), px(32)), date_s, font=mono, fill=FAINT, anchor="rt")

    tick_w = text_width(display, headline_ticker)
    base_y = 108
    draw.text((px(48), px(base_y)), headline_ticker, font=display, fill=leader_color, anchor="ls")
    draw.text((px(48 + tick_w), px(base_y)), headline_pct, font=display, fill=GREEN if model["returns"][leader] >= 0 else RED, anchor="ls")

    sub = f"vs the S&P 500 {sp}   ·   past year, indexed to 100"
    draw.text((px(50), px(128)), sub, font=sans, fill=DIM, anchor="lt")
    tag = "How hard the AI stack is pulling the market"
    tag_w = text_width(italic, tag)
    draw.text((px(W - 48 - tag_w), px(131)), tag, font=italic, fill=GOLD, anchor="lt")

    # Chart card, same panel treatment as the site.
    card = (40, 176, W - 40, H - 24)
    draw.rounded_rectangle(
        (px(card[0]), px(card[1]), px(card[2]), px(card[3])),
        radius=px(16),
        fill=PANEL,
        outline=LINE,
        width=max(1, SCALE),
    )

    plot_l, plot_r = 108, W - 68
    plot_t, plot_b = 198, 468
    dates = model["dates"]
    n = len(dates) - 1
    indexed = []
    for row in model["rows"]:
        vals = index_100(row["raw"])
        # Pad / trim to the date index. Alignment already shares one calendar.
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
        y_min, y_max = 90, 110
    if y_min == y_max:
        y_min -= 1
        y_max += 1
    pad = (y_max - y_min) * 0.08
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
        label = str(int(Decimal(format(v, ".10f")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)))
        draw.text((px(plot_l - 12), px(y)), label, font=axis_font, fill=FAINT, anchor="rm")

    # One label per month, dropped if it would collide with the previous one.
    month_labels = []
    seen_months = set()
    for i, iso in enumerate(dates):
        day = datetime.date.fromisoformat(iso[:10])
        key = (day.year, day.month)
        if key in seen_months:
            continue
        seen_months.add(key)
        show_year = not month_labels or month_labels[-1][0].year != day.year
        month_labels.append((day, i, month_label(iso, show_year)))
    placed = []
    for idx, (day, i, label) in enumerate(month_labels):
        x = x_of(i)
        anchor = "lt" if idx == 0 else "rt" if idx == len(month_labels) - 1 else "mt"
        label_w = text_width(axis_font, label)
        left = x if anchor == "lt" else x - label_w if anchor == "rt" else x - label_w / 2
        right = left + label_w
        if placed and left < placed[-1] + 8:
            continue
        draw.text((px(x), px(plot_b + 16)), label, font=axis_font, fill=FAINT, anchor=anchor)
        placed.append(right)

    # Benchmarks under the stocks; the leader on top so the headline color is traceable.
    order = [i for i, row in enumerate(model["rows"]) if row["bench"]]
    order += [i for i, row in enumerate(model["rows"]) if not row["bench"] and row["key"] != leader]
    order += [i for i, row in enumerate(model["rows"]) if row["key"] == leader]
    for i in order:
        row = model["rows"][i]
        runs = _polyline(indexed[i], x_of, y_of)
        width = 3.4 if row["key"] == leader else 2.15 if row["bench"] else 2.35
        _stroke(draw, runs, row["color"], width * SCALE, row["dash"])
        if runs and row["key"] == leader:
            ex, ey = runs[-1][-1]
            r = px(4.5)
            draw.ellipse((px(ex) - r, px(ey) - r, px(ex) + r, px(ey) + r), fill=row["color"])

    # Legend along the bottom of the card.
    items = []
    for tk, color in COMPANIES:
        pct = fmt_pct(model["returns"].get(tk))
        if pct:
            items.append((tk, pct, color, False))
    for tk, _label, color, _dash in BENCHES:
        pct = fmt_pct(model["returns"].get(tk))
        if pct:
            items.append((tk, pct, color, True))
    legend_font = font("mono", 13)
    sw = 11
    gap = 18
    pieces = []
    for tk, pct, color, bench in items:
        label = tk + " " + pct
        pieces.append((tk, pct, color, bench, text_width(legend_font, label)))
    def row_width(row):
        if not row:
            return 0
        return sum(sw + 8 + pw for *_, pw in row) + gap * (max(0, len(row) - 1))

    company_pieces = [p for p in pieces if not p[3]]
    bench_pieces = [p for p in pieces if p[3]]
    max_w = (card[2] - card[0]) - 48
    # Companies on the first line, every benchmark together on the next,
    # so a third index does not sit in the middle of the stock row.
    if company_pieces and bench_pieces and row_width(pieces) > max_w:
        rows = [company_pieces, bench_pieces]
    else:
        rows = [pieces]
    legend_top = 536 if len(rows) == 1 else 522
    for r_i, row in enumerate(rows):
        width = sum(sw + 8 + pw for *_, pw in row) + gap * (len(row) - 1)
        x = card[0] + ((card[2] - card[0]) - width) / 2
        y = legend_top + r_i * 28
        for tk, pct, color, bench, pw in row:
            if bench:
                draw.line((px(x), px(y + 6), px(x + sw), px(y + 6)), fill=color, width=max(2, px(2)))
            else:
                draw.rounded_rectangle(
                    (px(x), px(y), px(x + sw), px(y + sw)),
                    radius=px(2),
                    fill=color,
                )
            pct_color = GREEN if not pct.startswith("-") else RED
            ticker_w = text_width(legend_font, tk + " ")
            draw.text((px(x + sw + 8), px(y - 1)), tk + " ", font=legend_font, fill=INK, anchor="lt")
            draw.text((px(x + sw + 8 + ticker_w), px(y - 1)), pct, font=legend_font, fill=pct_color, anchor="lt")
            x += sw + 8 + pw + gap

    final = im.resize((W, H), Image.Resampling.LANCZOS)
    return final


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
        html_text, n = pattern.subn(lambda m, v=values[key]: m.group(1) + html.escape(v, quote=True) + m.group(2), html_text, count=1)
        if n != 1:
            sys.exit(f"did not find a single <meta {attr}=\"{key}\" content=\"…\"> to stamp")
    if 'content="summary_large_image"' not in html_text:
        sys.exit("twitter:card=summary_large_image is missing")
    if not image_url.startswith("https://"):
        sys.exit("card image URL is not absolute")
    return html_text


def write_outputs(data, out_path, html_path, origin):
    model = build_model(data)
    image = draw_card(model)
    if image.size != (W, H):
        sys.exit(f"card is {image.size}, expected {(W, H)}")
    blob = png_bytes(image)
    digest = hashlib.sha256(image.tobytes()).hexdigest()[:10]
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(blob)
    hashed = out_path.with_name(f"og-{digest}.png")
    hashed.write_bytes(blob)
    origin = origin.rstrip("/")
    image_url = f"{origin}/{hashed.name}"
    print(f"title: {model['title']}")
    print(f"description: {model['description']}")
    print(f"image: {image_url}")
    print(f"wrote {out_path} and {hashed} ({len(blob)} bytes, {W}x{H})")
    if html_path:
        path = Path(html_path)
        stamped = stamp_html(path.read_text(encoding="utf-8"), model["title"], model["description"], model["alt"], image_url)
        path.write_text(stamped, encoding="utf-8")
        print(f"stamped {path}")
    return model, image_url


def _fixture():
    n = 60
    end = datetime.date(2026, 11, 30)
    start = end - datetime.timedelta(days=7 * (n - 1))
    dates = [(start + datetime.timedelta(days=7 * i)).isoformat() for i in range(n)]

    def walk(start_px, end_px):
        return [round(start_px + (end_px - start_px) * i / (n - 1), 4) for i in range(n)]

    series = {
        "NVDA": walk(100, 90),
        "AMD": walk(100, 250),
        "MU": walk(80, 88),
        "TSM": walk(140, 150),
        "AVGO": walk(170, 160),
        "GOOGL": walk(150, 160),
        # Listed near the end of the sample. Leading empties, then a short run.
        "ANT": [None] * (n - 6) + [80, 81, 82, 83, 84, 86],
    }
    benches = {"SPX": walk(5000, 5500), "DJIA": walk(40000, 42000), "NDX": walk(16000, 21000)}
    return {
        "meta": {"generated": "2026-12-02T00:00:00.000000Z", "end": dates[-1]},
        "weekly": {"dates": dates, "series": series, "benches": benches},
    }


def self_test():
    # Rounding matches Number#toFixed for the values the legend actually shows.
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
        if got != expected:
            sys.exit(f"fmt_pct({value}) = {got}, expected {expected}")

    # 1Y window length matches the page: Math.round(12 * 4.33) === 52.
    if max(2, round(12 * 4.33)) != 52:
        sys.exit("1Y window is not 52 bars")

    data = _fixture()
    model = build_model(data)
    if model["leader"] != "AMD":
        sys.exit(f"fixture leader is {model['leader']}, expected AMD")
    if fmt_pct(model["returns"]["AMD"]) != fmt_pct((250 / 100 - 1) * 100) and model["returns"]["AMD"] < 100:
        sys.exit("fixture AMD return looks wrong")
    # Window is the last 52 points of an 80% rise spread over 59 steps,
    # so the window return is smaller than the full-sample double. Just check the sign and the winner.
    if model["returns"]["AMD"] <= model["returns"]["SPX"]:
        sys.exit("fixture AMD should beat the S&P 500")
    if not model["title"].startswith("AI Market Pull · AMD "):
        sys.exit(f"unexpected title {model['title']}")
    if len(model["title"]) > 70 or len(model["description"]) > 200:
        sys.exit("card copy exceeds X's title or description limit")
    if not model["description"].startswith("AMD "):
        sys.exit("description should lead with the top mover")
    if "Nasdaq-100" not in model["description"] or "Dow" not in model["description"]:
        sys.exit("description should name the Dow and the Nasdaq-100")
    if "vs S&P" not in model["title"]:
        sys.exit("title should keep the S&P comparison")
    if "Nasdaq-100" not in model["alt"] or "Dow" not in model["alt"] or "S&P 500" not in model["alt"]:
        sys.exit("image alt should name the S&P 500, the Dow, and the Nasdaq-100")
    if not model["alt"].startswith("AI Market Pull chart"):
        sys.exit("image alt should name AI Market Pull")
    bench_rows = [row for row in model["rows"] if row["bench"]]
    if [row["key"] for row in bench_rows] != ["SPX", "DJIA", "NDX"]:
        sys.exit(f"card benchmarks { [row['key'] for row in bench_rows] }")
    ndx = bench_rows[-1]
    if ndx["color"] != (0x9D, 0xC4, 0xF5) or ndx["dash"] != (12, 5):
        sys.exit("Nasdaq-100 color or dash drifted from the page")

    page = (Path(__file__).resolve().parent / "index.html").read_text(encoding="utf-8")
    block = re.search(r"const UNIVERSE=\[(.*?)\];", page, re.S)
    if not block:
        sys.exit("index.html has no UNIVERSE")
    page_tickers = re.findall(r'tk:"([A-Z]+)"', block.group(1))
    card_tickers = [tk for tk, _ in COMPANIES]
    if page_tickers != card_tickers:
        sys.exit(f"universe order {page_tickers} != card {card_tickers}")
    page_colors = {
        tk: color.lower()
        for tk, color in re.findall(r'tk:"([A-Z]+)"[^}]*?color:"(#[0-9a-fA-F]{6})"', block.group(1))
    }
    for tk, rgb in COMPANIES:
        hex_color = "#{:02x}{:02x}{:02x}".format(*rgb)
        if page_colors.get(tk) != hex_color:
            sys.exit(f"{tk} color {hex_color} != page {page_colors.get(tk)}")

    bench_block = re.search(r"const BENCHES=\[(.*?)\];", page, re.S)
    if not bench_block:
        sys.exit("index.html has no BENCHES")
    page_benches = re.findall(
        r'tk:"([A-Z]+)"[^}]*?nm:"([^"]*)"[^}]*?color:"(#[0-9a-fA-F]{6})"[^}]*?dash:"([^"]*)"',
        bench_block.group(1),
    )
    card_benches = [
        (tk, "#{:02x}{:02x}{:02x}".format(*rgb), " ".join(str(n) for n in dash))
        for tk, _label, rgb, dash in BENCHES
    ]
    page_bench_style = [(tk, color.lower(), dash) for tk, _nm, color, dash in page_benches]
    if page_bench_style != card_benches:
        sys.exit(f"benchmark style {page_bench_style} != card {card_benches}")
    if not any(tk == "NDX" and nm == "Nasdaq-100" for tk, nm, _color, _dash in page_benches):
        sys.exit("page BENCHES is missing the Nasdaq-100 label")
    if "<h1>AI Market <em>Pull</em></h1>" not in page:
        sys.exit("page heading is not AI Market Pull")
    if 'property="og:site_name" content="AI Market Pull"' not in page:
        sys.exit("og:site_name is not AI Market Pull")
    if "The Index Lab" in page or "TICKERSCOPE" in page or "· TickerScope" in page:
        sys.exit("old brand is still user-facing on the page")
    mono_f = font("mono", 13)
    word = "AI MARKET PULL"
    tracking = 3.2
    word_w = text_width(mono_f, word) + tracking * (len(word) - 1)
    date_w = text_width(mono_f, model["as_of"].upper())
    if 48 + word_w + 28 + date_w > W - 48:
        sys.exit("wordmark collides with the date")
    tag_w = text_width(font("italic", 16), "How hard the AI stack is pulling the market")
    sp = fmt_pct(model["returns"].get("SPX"))
    sub = f"vs the S&P 500 {sp}   ·   past year, indexed to 100"
    sub_w = text_width(font("sans", 18), sub)
    if 50 + sub_w + 24 + tag_w > W - 48:
        sys.exit("tagline collides with the card subtitle")

    ant = next(row for row in model["rows"] if row["key"] == "ANT")
    indexed = index_100(ant["raw"])
    if indexed[0] is not None or not any(v is None for v in indexed) or not any(is_num(v) for v in indexed):
        sys.exit("ANT short series was not drawn from its first close")
    if ant["raw"][0] is not None:
        sys.exit("ANT window should still start empty")

    image = draw_card(model)
    if image.size != (W, H):
        sys.exit(f"size {image.size}")
    blob = png_bytes(image)
    if blob[:8] != b"\x89PNG\r\n\x1a\n":
        sys.exit("output is not a PNG")
    # IHDR width/height, big-endian, right after the 8-byte signature and 8-byte chunk header.
    width = int.from_bytes(blob[16:20], "big")
    height = int.from_bytes(blob[20:24], "big")
    if (width, height) != (W, H):
        sys.exit(f"PNG IHDR is {width}x{height}")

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
    url = f"{SITE}/og-{'abc123def4'}.png"
    stamped = stamp_html(sample, model["title"], model["description"], model["alt"], url)
    if url not in stamped:
        sys.exit("absolute image URL was not written")
    if "placeholder" in stamped or "example.test" in stamped:
        sys.exit("stamp left a placeholder behind")
    if stamped.count('content="summary_large_image"') != 1:
        sys.exit("twitter card type changed")
    # Ampersands in the copy must be escaped inside attributes.
    if "S&P" in stamped and "S&amp;P" not in stamped:
        sys.exit("ampersand was not escaped")
    print("self-test ok")
    print(f"  fixture title: {model['title']}")


def main():
    parser = argparse.ArgumentParser(description="Render the AI Market Pull share card.")
    parser.add_argument("--data", default="data.json")
    parser.add_argument("--out", default="og.png")
    parser.add_argument("--html", help="HTML file whose og:/twitter: tags are rewritten")
    parser.add_argument("--origin", default=SITE)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    data = json.loads(Path(args.data).read_text(encoding="utf-8"))
    write_outputs(data, args.out, args.html, args.origin)


if __name__ == "__main__":
    main()

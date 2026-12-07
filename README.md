# AI Market Pull

How hard the AI stack is pulling the market. A static web app with no runtime
dependencies. It charts seven stocks — Nvidia (NVDA), AMD, Micron (MU), TSMC
(TSM), Broadcom (AVGO), Google (GOOGL), and Anthropic (ANT, Nasdaq, first
traded 19 November 2026) — against the S&P 500, the Dow, and the Nasdaq-100.
Line and candlestick views, an equal-weight combined index of the stocks you
leave on, horizon windows (1M, 3M, 6M, 1Y, 3Y, and 10Y), indexed / raw /
log scales, and an as-of date. The headline under the title is that stack
against the indexes you leave on, over the horizon on screen, and the spread
in percentage points. A slider under the chart moves the day that horizon
ends on.

Click a ticker to show or hide it. All and None set the whole list.
Alt-click, or hold a ticker, to show only that one. The chart needs at
least one stock; with none selected it says so instead of drawing an empty
index. Benchmarks toggle the same way. The address bar keeps the subset in
`t` (omitted when every stock is on, `none` when the list is clear) and the
benchmarks in `b` (same rules, tickers `SPX`, `DJIA`, and `NDX`). An older
link with no `t` still shows every stock, and a link with no `b` shows every
benchmark. A link that already lists benchmarks, such as `b=SPX,DJIA`, keeps
that list, so the Nasdaq-100 stays off until the link includes `NDX`. The
address bar stays on this page. Copy link and Share on X use a dated stub
for the as-of day, the horizon, and the aggregation, and the line they post
is the move on the chart.

Anthropic's history starts on 19 November 2026. Daily and weekly series
begin at its first real close; earlier dates stay empty rather than zero.
The combined index is an equal-weight of the selected stocks that already
have a close at or before the window's first bar. Closes forward-fill after
the first print, so a number on that bar means the name was already listed.
Each stock that qualifies is re-based at that close, and the line starts at
100. A name that lists later is left out of the average for that window.
The headline, the Companies count, the share line, and the baked card all
use that same set. The page says so, for example "ANT not in the 1M average:
listed Nov 19, 2026", and the count reads "equal-weight · 6 names". Once the
window starts on or after the first close, the name joins on its own. If
every selected name is in that position, the combined line stays empty and
the page says why instead of printing a return. The individual chart still
draws the listing from its first point and marks that point ("listed Nov
19"). Weekly bars are stamped on Monday; a listing later that week still
uses the daily session date. A page opened with no query string opens on
lines, the combined index, and 3M.
1M, 3M, and 6M use daily bars. 1Y, 3Y, and 10Y use the weekly series. 10Y
is the last 520 weekly bars.

- **Live:** https://andrey-stepantsov.github.io/tickerscope/
- **Data** comes from the Yahoo Finance v8 chart API. CI runs `fetch_data.py`
  and bakes `data.json` into the GitHub Pages deploy. Daily bars feed the
  1M–6M horizons. Weekly bars, folded onto one Monday calendar and starting in
  1990, feed 1Y, 3Y, and 10Y. Benchmarks are the S&P 500 (`^GSPC`), the Dow
  (`^DJI`), and the Nasdaq-100 (`^NDX`). Yahoo stamps `^DJI` on Wednesdays
  for a long history request. `^NDX` matches the S&P: Monday stamps, plus one
  bar dated "now" inside the open week. Both fold onto the same Monday
  calendar as the stocks. The fetch still starts in 1990 so the file keeps
  history older than the chart window; 10Y is the last ten years of that
  weekly series, ending at the latest bar. `data.json` is not committed.

## Local development

```
python3 fetch_data.py --self-test   # calendar + sanity checks, no network
python3 fetch_data.py               # writes data.json (Yahoo daily + weekly OHLC)
python3 -m http.server              # then open http://localhost:8000
```

Opening `index.html` via `file://` cannot load `data.json`; browsers block
that fetch. Use a local server.

The address bar keeps the current view (which stocks, which benchmarks,
horizon, lines or candles, individual or combined, indexed / raw / log, and
the as-of date when it is not the latest bar).
Lines and the indexed scale stay out of the query when they are selected.
`asof` is omitted when the chart ends on the latest bar, which is what a
link with no `asof` opens. A date snaps to the last trading bar on or before
it. The window then ends on that bar, and the headline, the combined index,
the short-history rule, the Companies count, and the share line all use that
slice. The slider under the chart runs from the earliest bar that still fills
the selected horizon up to the latest bar, one trading day per step. Arrow
keys, Home, End, and touch all move it. Latest puts it back on the newest bar.
The horizon is always written, including
3M. Aggregation is always written too, as `agg=combined` or `agg=individual`.
Combined is the default now, and older links omitted `agg` to mean individual,
so a missing `agg` can no longer mean "whatever the default is." A bare URL,
with no query string, opens on lines, combined, and 3M. Once the chart loads,
that address becomes `range=3M&agg=combined`. An older link that already names
a view and leaves `agg` out still opens as individual. `range=1M` is the
previous default horizon, and `range=3Y&chart=candles` is an older candlestick link; both
stay individual, and the address bar gains `agg=individual` when the page
rewrites them. A link that already says `agg=combined` or `agg=individual`
follows that value. The long horizon is `range=10Y`. Older links with
`range=Max` open as 10Y, and the address bar is rewritten to `range=10Y`.
The post is one line over the horizon you picked. The default page is the
combined line chart, so that line is the headline: the selected stocks that
cover the window versus the indexes left on, and the spread. Other views
still post the move on screen versus the S&P 500. A combined view uses only
the stocks that are turned on and that have a close at the start of the
window.
The equal-weight benchmark line includes the S&P 500, the Dow, and the
Nasdaq-100.

Copy link and Share on X do not post the address-bar URL. They post a dated
stub, `/s/<YYYY-MM-DD>/<range>-<agg>/`, for the trading day the chart ends
on — the latest bar when the slider says Latest. A ticker subset, hidden
benchmarks, candles, or another scale are appended as a query (`t`, `b`,
`chart`, `scale`, `idx`, `candle`). The stub's tags point at the card for
that day, horizon, and aggregation, then a meta refresh and a script send a
person to this page with `range`, `agg`, `asof`, and those extra params. X
caches a card by the page URL, so a new day is a new URL and a new card. An
older link such as `?range=6M&agg=individual` still opens that view on the
latest bar; it does not unfurl a matching card, because X reads the HTML and
not the query string.

The twelve undated stubs, `/s/<range>-<agg>/`, stay for links already shared.
Each one still shows the latest card for that view and redirects without
`asof`, so it opens the latest bar.

The baked card is every stock and every benchmark that covers the horizon
ending that day.
Combined draws the equal-weight AI stack, solid gold, against the equal-weight
S&P 500, Dow, and Nasdaq-100, dashed, indexed to 100. A name with no close at
the window's first bar is left out of that line and out of the headline on
both cards. Individual draws each line, and a listing's first point is
labeled. The headline on both is the page's pull line for that horizon, the
two combined numbers and the spread, not a single stock. A subset or a hidden
benchmark still shares that full card, and the link opens the subset. The
note under the buttons says so. One card per horizon and aggregation, for the
latest bar and for each trading day in the last 30 calendar days, is the set
Pages can ship. A card per subset is not.

```
python3 render_card.py --self-test
python3 render_card.py --data data.json --site _site
```

`render_card.py` needs Pillow. `fetch_data.py` does not. Each card is a
1200×628 PNG. The latest file is `og-<range>-<agg>-<hash>.png`. A dated card
is `og-<end>-<range>-<agg>-<hash>.png`, and an identical image is stored
once. The hash is of the file, so a new chart is a new URL and a cache
cannot keep the previous one. The root page's tags are the default view,
combined over 3M, latest bar. `_site/` is build output and is not committed.
The dated pages are regenerated from `data.json` on each build. The repo
does not keep them.

CI writes a stub and a card for every trading day in the last 30 calendar
days ending on the latest bar, for all six horizons and both aggregations.
The calendar is the daily sessions plus any weekly Monday in that span, so
a 1Y share of a Monday the weekly series owns still has a file. The numbers
are the page's numbers for that as-of date: the window ends on the last bar
on or before it, with the same coverage rule. A dated URL older than those
30 days has no file. GitHub Pages serves the build's `404.html`. Its tags
point at a neutral card, the name and the tagline and no figures, and a
script on that page still redirects to the chart with `asof` and the
passthrough params. There is no meta refresh on that page, so a crawler
does not follow one onto today's card.

## Deploy

`.github/workflows/deploy.yml` fetches data, renders the share cards and
stub pages (the twelve latest views, plus every trading day in the last 30
calendar days), and deploys to GitHub Pages on pushes to `main`, on weekday
cron (21:17 UTC), and from the Actions tab. Python stays on 3.13. The render
step prints how many cards it drew, how large the PNGs are, and how many
seconds it took.

GitHub turns scheduled workflows off in a public repo after 60 days without a
commit. The cron running does not count, and a workflow that is already
disabled does not run, so it cannot turn itself back on.
`.github/workflows/keepalive.yml` covers that: it re-enables the deploy
workflow when the state is `disabled_inactivity`, and if `main` has been quiet
for 40 days it pushes one empty commit so the 60-day clock resets. See the
comments in that file for the token permissions this needs.

If the Actions tab still shows "Build & deploy site" as disabled after this is
merged, enable that workflow once and run it. A bad Yahoo response fails the
weekly build instead of publishing a broken `data.json`. If only the daily
pull fails, the site keeps the weekly series for every horizon.

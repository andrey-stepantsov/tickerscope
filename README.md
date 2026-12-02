# TickerScope

A static web app with no runtime dependencies. It charts seven stocks —
Nvidia (NVDA), AMD, Micron (MU), TSMC (TSM), Broadcom (AVGO), Google (GOOGL),
and Anthropic (ANT, Nasdaq, first traded 19 November 2026) — against the
S&P 500 and the Dow. Line and candlestick views, an equal-weight combined
index of the stocks you leave on, horizon windows (1M, 3M, 6M, 1Y, 3Y, and
10Y), and indexed / raw / log scales.

Click a ticker to show or hide it. All and None set the whole list.
Alt-click, or hold a ticker, to show only that one. The chart needs at
least one stock; with none selected it says so instead of drawing an empty
index. The address bar keeps the subset in `t` (omitted when every stock is
on, `none` when the list is clear). An older link with no `t` still shows
every stock. Copy link and Share on X use that address, and the line they
post is the move on the chart.

Anthropic's history starts on 19 November 2026. Daily and weekly series
begin at its first real close; earlier dates stay empty rather than zero.
The combined index re-bases each selected stock at its first close inside
the window, so a new listing does not need a full year of bars. A page with
no range opens on 1M. 1M, 3M, and 6M use daily bars. 1Y, 3Y, and 10Y use
the weekly series. 10Y is the last 520 weekly bars.

- **Live:** https://andrey-stepantsov.github.io/tickerscope/
- **Data** comes from the Yahoo Finance v8 chart API. CI runs `fetch_data.py`
  and bakes `data.json` into the GitHub Pages deploy. Daily bars feed the
  1M–6M horizons. Weekly bars, folded onto one Monday calendar and starting in
  1990, feed 1Y, 3Y, and 10Y. The fetch still starts in 1990 so the file
  keeps history older than the chart window; 10Y is the last ten years of
  that weekly series, ending at the latest bar. `data.json` is not committed.

## Local development

```
python3 fetch_data.py --self-test   # calendar + sanity checks, no network
python3 fetch_data.py               # writes data.json (Yahoo daily + weekly OHLC)
python3 -m http.server              # then open http://localhost:8000
```

Opening `index.html` via `file://` cannot load `data.json`; browsers block
that fetch. Use a local server.

The address bar keeps the current view (which stocks, horizon, lines or
candles, individual or combined, indexed / raw / log). Copy link and Share
on X use that URL. A page with no range opens on 1M. The long horizon is
`range=10Y`. Older links with `range=Max` open as 10Y, and the address bar
is rewritten to `range=10Y`. The post is one line: the move on screen versus
the S&P 500, over the horizon you picked. A combined view uses only the stocks
that are turned on.

```
python3 render_card.py --self-test
python3 render_card.py --data data.json --out og.png --html index.html
```

`render_card.py` needs Pillow. `fetch_data.py` does not. The card is a
1200×628 PNG of the past year, indexed to 100, in the same colors as the
page. GitHub Pages cannot draw a different image for each shared view, so
every link unfurls this one card. The published file is `og-<hash>.png`;
the hash is of the pixels, so a new chart is a new URL.

## Deploy

`.github/workflows/deploy.yml` fetches data, renders the share card, and
deploys to GitHub Pages on pushes to `main`, on weekday cron (21:17 UTC), and
from the Actions tab.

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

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
note under the buttons says so when the link is not that full chart, and
when the date has no frozen card. One card per horizon and aggregation, for
the latest bar and for each trading day that has been frozen, is the set
Pages ships. A card per subset is not.

```
python3 render_card.py --self-test
python3 cards_archive.py self-test   # several simulated deploys, then a prune
python3 backfill_cards.py self-test  # a short history fill, then a no-op rerun
python3 render_card.py --data data.json --site _site
python3 cards_archive.py publish --data data.json --site _site
```

`render_card.py` needs Pillow. `fetch_data.py` does not. `cards_archive.py`
uses both. Each card is a 1200×628 PNG. The latest file is
`og-<range>-<agg>-<hash>.png`. A dated card is
`og-<date>-<range>-<agg>-<hash>.png`. The hash is of the stored file, so a
new chart is a new URL. Deploy runs `pngquant` (quality 70–95) on each new
PNG; without that binary, Pillow quantizes to 256 colors instead. The log
prints the optimized truecolor size and the stored size. The root page's
tags are the default view, combined over 3M, latest bar. `_site/` is build
output and is not committed.

Dated cards are not rebuilt from `data.json` on later deploys. They are
frozen on an orphan branch named `cards` (see Deploy). `publish` without
`--push` only fills `_site`. It does not update the branch.

CI freezes a stub and a card for every trading day in the last 30 calendar
days that the branch does not already have, for all six horizons and both
aggregations. That 30-day window is only the catch-up. The first deploy
seeds it, which is the set the previous build used to publish and then
throw away. After that, a run adds the new session and any session inside
the window that a failed run missed. A file that is already on the branch
is not drawn again, so the preview stays the chart from that session even
if a close is revised later.

The calendar is the daily sessions plus any weekly Monday in that span, so
a 1Y share of a Monday the weekly series owns still has a file. The numbers
are the page's numbers for that as-of date: the window ends on the last bar
on or before it, with the same coverage rule. PNGs are kept for 3 years,
both aggregations. The stub HTML is kept after that, because each file is a
few kilobytes. When a PNG is deleted, its stub stays at the same URL, still
HTTP 200, and its tags point at the neutral card.

A session the published data can still name inside those 3 years, and that
was never frozen, still gets a stub in the Pages artifact. The stub uses
the neutral card and no figures, so the URL returns 200 instead of
falling through to `404.html`. Daily history covers about a year, and the
weekly series covers the Mondays before that. A weekday older than the
daily year is not in `data.json`, so it is not in that set: the URL is
`404.html` until the backfill writes a real stub for it. The archive
starts at the earliest frozen card. Before the backfill that is the first
seed; after a full run it is the start of the three-year window. `404.html`
remains for any other missing path. Its
tags point at the same neutral card, and a script on that page still
redirects to the chart with `asof` and the passthrough params. There is no
meta refresh on that page, so a crawler does not follow one onto today's
card. The neutral image itself is `og-neutral.png`, rewritten on each
deploy, and is not stored on the cards branch.

## Deploy

`.github/workflows/deploy.yml` fetches data, renders the twelve latest
cards, freezes any new dated cards onto the `cards` branch, and deploys to
GitHub Pages on pushes to `main`, on weekday cron (21:17 UTC), and from the
Actions tab. Python stays on 3.13. The job log and the step summary record
the PNG compression, the cards-branch size, and the artifact size.

The `cards` branch is an orphan. It is not merged into `main`, and Pages is
not built from it directly. Each deploy checks out `main`, then fetches
`cards` and commits only the stubs and PNGs that were not there yet. The
artifact is the app and `data.json` from that run, the twelve undated
latest stubs, and the contents of `cards`. `data.json` is still never
committed, on `main` or on `cards`.

Both aggregations stay for 3 years. A card dated before the same calendar
day three years earlier is deleted by
`.github/workflows/prune-cards.yml`. That workflow runs Sunday at 16:17 UTC
and from the Actions tab. It leaves the stubs in place and points them at
the neutral card, then writes the branch back as a single commit with no
parent and force-pushes `refs/heads/cards` only. That commit is built in a
temporary repository. The push uses the workflow token already stored on
the job checkout (`http.extraheader` from `actions/checkout`); the script
copies that header onto the temporary repository and does not print it.
`main` is not force-pushed. The deleted images are no longer in the branch
history; GitHub drops the unreachable blobs on its own schedule. The job summary
records the size and the file counts. The run fails if the cards branch or
the assembled Pages artifact is over 900 MB. Deploy checks the same cap
before it uploads the artifact.

Deploy, the prune workflow, and the manual backfill share the `pages`
concurrency group, and none of them cancels the others. A new deploy waits
instead of aborting a force-push or a backfill, and a prune waits instead
of reading the branch mid-commit.

The deploy token needs `contents: write` to push `cards`, plus the existing
`pages: write` and `id-token: write`. The repository Actions setting has to
be "Read and write permissions", the same requirement keepalive already
documents. The `cards` branch has to allow a force-push; a ruleset that
blocks every force-push will fail the weekly job until `cards` is exempt.
The first successful deploy creates the branch. Until that run, there is
nothing to prune.

GitHub turns scheduled workflows off in a public repo after 60 days without a
commit. The cron running does not count, and a workflow that is already
disabled does not run, so it cannot turn itself back on. A commit on
`cards` counts as repository activity. `.github/workflows/keepalive.yml`
still covers a quiet stretch: it re-enables the deploy workflow when the
state is `disabled_inactivity`, and if `main` has been quiet for 40 days it
pushes one empty commit so the 60-day clock resets. See the comments in
that file for the token permissions this needs. The keepalive workflow
itself is unchanged.

If the Actions tab still shows "Build & deploy site" as disabled after this is
merged, enable that workflow once and run it. A bad Yahoo response fails the
weekly build instead of publishing a broken `data.json`. If only the daily
pull fails, the site keeps the weekly series for every horizon.

## Backfill older share cards

`.github/workflows/backfill.yml` is manual. It does not run on a schedule
and it does not run on push. After this file is on `main`, open the
Actions tab, choose "Backfill frozen share cards", and use "Run workflow".
Leave the inputs on `auto`, or set either one to a `YYYY-MM-DD` date.

- `start_date` defaults to today (UTC) minus 3 years, the same cutoff the
  weekly prune uses. A leap day lands on 28 February.
- `end_date` defaults to the earliest date already seeded: the start of the
  run of frozen cards that reaches the latest one. That is the deploy's
  catch-up window until a backfill connects to it. Slots that already have
  a stub are skipped, so a second run with the same dates draws nothing.

The job fetches its own history from the Yahoo v8 chart API, the same
source as `fetch_data.py`. `data.json` only carries about a year of daily
bars, and weekly bars before that are Mondays, which is why a weekday from
two years ago used to 404. The backfill asks for daily bars across the
three-year window (plus the six months a 6M card needs before the first
day) and weekly bars from 1990, for NVDA, AMD, MU, TSM, AVGO, GOOGL, ANT,
`^GSPC`, `^DJI`, and `^NDX`. It then draws every date on the page's calendar in that range — a daily
session, or a weekly Monday the long chart can land on — for all six
horizons and both aggregations, and only where the `cards` branch has no
stub yet. A weekday older than the year in `data.json` is in this daily
history, so its stub is a real card instead of `404.html`.

Anthropic is handled by the page's short-history rule. ANT first traded on
19 November 2026, so a card for an earlier day leaves it out of the average
and says when it listed. The combined count is the names that already have
a close at the start of that window.

Each new PNG goes through pngquant at quality 70–95, same as deploy.
Without that binary, Pillow quantizes to 256 colors. The new files land in
one commit on `refs/heads/cards`, a fast-forward, not a force-push. `main`
is not updated. The weekly prune can still fold the branch into a single
parentless commit later. The run stops before the branch would pass 900 MB:
the card that would cross the cap is not written, the cards that fit are
committed, and the job fails so the stop is visible. A later run continues
from the stubs already there.

The log and the step summary record the card count, the planning estimate
for a full window (about 9,000 cards, 35 minutes, and 540 MB), the measured
runtime, and the final size of the `cards` branch.

Backfilled cards are drawn from current data and the current card code.
They are the chart the page would draw today for that as-of date, not a
picture taken on that day. A close Yahoo revises later, or a change to the
card, is what a backfill run records. A stub that is already on the branch
is not opened for drawing, including one the weekly prune has already
pointed at the neutral card.

The commit does not publish the site. Run "Build & deploy site" afterward,
or wait for the next weekday deploy, so Pages picks up the new stubs. Until
that deploy, a date older than the daily year still has no file on the live
site. The next deploy copies the branch into the artifact, including a
Wednesday from two years ago, and stamps the archive start at the earliest
frozen day. That URL is then the frozen card instead of `404.html`.

The workflow needs `contents: write`, and the repository Actions setting
has to be "Read and write permissions", the same requirement as deploy and
keepalive. It shares the `pages` concurrency group, so it waits for a
deploy or a prune instead of committing the branch at the same time. Yahoo
can rate-limit a burst of chart calls; the fetch retries each symbol a few
times and then fails the job without pushing a partial history. The first
deploy has to have created `cards` before a backfill that expects a seed.
With an empty branch, `auto` for the end date means today.

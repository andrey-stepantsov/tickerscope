# TickerScope

A zero-dependency static web app comparing seven equities (Intel, Nvidia, Nokia,
Microsoft, Tesla, Google, AMD) against the S&P 500 and the Dow Jones. Line and
candlestick views, an equal-weight combined index, horizon windows (1M–3Y and
Max), and indexed / raw / log scales.

- **Live:** https://andrey-stepantsov.github.io/tickerscope/
- **Data** comes from the Yahoo Finance v8 chart API. CI runs `fetch_data.py`
  and bakes `data.json` into the GitHub Pages deploy. Daily bars feed the
  1M–6M horizons. Weekly bars, folded onto one Monday calendar and starting in
  1990, feed 1Y, 3Y, and Max. `data.json` is not committed.

## Local development

```
python3 fetch_data.py --self-test   # calendar + sanity checks, no network
python3 fetch_data.py               # writes data.json (Yahoo daily + weekly OHLC)
python3 -m http.server              # then open http://localhost:8000
```

Opening `index.html` via `file://` cannot load `data.json`; browsers block
that fetch. Use a local server.

## Deploy

`.github/workflows/deploy.yml` fetches data and deploys to GitHub Pages on
pushes to `main`, on weekday cron (21:17 UTC), and from the Actions tab.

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

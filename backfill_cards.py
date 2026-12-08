#!/usr/bin/env python3
"""Backfill frozen share cards for dates data.json does not carry daily.

Deploy freezes about the last 30 calendar days. data.json only has about a
year of daily bars, and the weekly series before that is Mondays, so a
weekday from two years ago has no stub and GitHub Pages serves 404.html.
This command fetches that daily history itself, from the same Yahoo v8
chart API as fetch_data.py, and draws each missing (date, range, agg).

An existing stub is not opened. The new files are one commit on
refs/heads/cards, a fast-forward. main is not updated. The run stops before
the branch would pass 900 MB: the card that would cross the cap is not
written, the cards that fit can still be pushed, and the process exits
non-zero so the stop is visible.

Backfilled cards are drawn from current data and the current card code.
They are the chart the page would draw today for that as-of date.

Usage:
    python3 backfill_cards.py self-test
    python3 backfill_cards.py backfill --push
    python3 backfill_cards.py backfill --start 2024-12-02 --end 2024-12-06 --push
"""
import argparse
import datetime
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import cards_archive as ca
import fetch_data as fd
import render_card as rc

# 6M is 126 daily bars. 220 calendar days covers that plus holidays, so the
# first day in the range still has a full short window.
DAILY_LOOKBACK_DAYS = 220
WEEKLY_START = "1990-01-01"
# A full three-year pass: ~252 sessions a year, 12 cards, ~60 KB stored.
PLAN_CARDS = 9000
PLAN_MINUTES = 35
PLAN_MB = 540
PACK_KEYS = ("dates", "series", "ohlc", "benches", "benchOhlc")


def _expect(condition, message):
    if not condition:
        sys.exit(message)


def _is_auto(value):
    return value is None or str(value).strip().lower() in ("", "auto")


def _parse_day(value, label):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value or ""):
        sys.exit(f"{label} must be YYYY-MM-DD, got {value!r}")
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        sys.exit(f"{label} is not a real date: {value}")
    return value


def resolve_bounds(start, end, today, seeded):
    """Default start is the 3-year cutoff. Default end is the seeded run."""
    if not isinstance(today, datetime.date):
        sys.exit(f"today must be a date, got {today!r}")
    if _is_auto(start):
        start = ca.retention_cutoff(today).isoformat()
    else:
        start = _parse_day(str(start).strip(), "--start")
    if _is_auto(end):
        end = seeded or today.isoformat()
    else:
        end = _parse_day(str(end).strip(), "--end")
    if start > end:
        sys.exit(f"start {start} is after end {end}")
    return start, end


def plan_for(n_cards):
    """Minutes and megabytes at the full-window planning rate."""
    n = max(0, int(n_cards))
    return (n * PLAN_MINUTES / PLAN_CARDS, n * PLAN_MB / PLAN_CARDS)


def _fmt_span(minutes):
    if minutes <= 0:
        return "0s"
    if minutes < 1:
        return f"~{max(1, round(minutes * 60))}s"
    if minutes < 10:
        return f"~{minutes:.1f} min"
    return f"~{minutes:.0f} min"


def trading_days(data, start, end):
    """Page calendar inside the range: daily sessions and weekly Mondays."""
    return [day for day in rc.calendar_dates(data) if start <= day <= end]


def earliest_seeded(complete, calendar):
    """Start of the frozen run that reaches the latest complete day.

    Walking back from that day, the first calendar date that is not frozen
    stops the run. A partial backfill that has not met the deploy seed does
    not move this date, so a later run with the default end keeps filling
    the gap.
    """
    if not complete:
        return None
    latest = max(complete)
    days = [day for day in calendar if day <= latest]
    seed_start = None
    for day in reversed(days):
        if day not in complete:
            break
        seed_start = day
    if seed_start is None and latest in complete and latest not in set(calendar):
        return latest
    return seed_start


def complete_days(root):
    """Days whose every range × agg stub points at a frozen PNG."""
    root = Path(root)
    needed = [(range_key, agg) for range_key in rc.RANGES for agg in rc.AGGS]
    day_root = root / "s"
    if not day_root.is_dir():
        return set()
    done = set()
    for day_dir in day_root.iterdir():
        if not day_dir.is_dir() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day_dir.name):
            continue
        if _day_complete(day_dir, needed):
            done.add(day_dir.name)
    return done


def _day_complete(day_dir, needed):
    for range_key, agg in needed:
        stub = day_dir / f"{range_key}-{agg}" / "index.html"
        if not stub.is_file():
            return False
        text = stub.read_text(encoding="utf-8")
        if not ca.PNG_IN_HTML.search(text):
            return False
    return True


def count_slots(dest, days):
    missing = present = 0
    dest = Path(dest)
    for day in days:
        for range_key in rc.RANGES:
            for agg in rc.AGGS:
                stub = dest / "s" / day / f"{range_key}-{agg}" / "index.html"
                if stub.is_file():
                    present += 1
                else:
                    missing += 1
    return missing, present


def _require_packs(data):
    if rc._pack(data.get("daily")) is None or rc._pack(data.get("weekly")) is None:
        sys.exit("backfill needs both a daily and a weekly series")


def _log_ant(daily):
    dates = daily.get("dates") or []
    closes = (daily.get("series") or {}).get("ANT") or []
    first = None
    n = 0
    for i, value in enumerate(closes):
        if not rc.is_num(value) or value == 0:
            continue
        n += 1
        if first is None and i < len(dates):
            first = dates[i]
    print(f"ANT: {n} daily closes, first {first or 'none'}; earlier dates stay empty")
    if first and dates and first > dates[0]:
        print("ANT is a short listing; cards before that date leave it out of the average")
    return first


def _pack(block):
    return {key: block[key] for key in PACK_KEYS}


def load_history(daily_start, today):
    """Weekly bars from 1990, daily bars across the backfill window.

    The same fetch and the same short-listing alignment as fetch_data.py.
    A Monday-only daily calendar is refused: that is the hole this job fills.
    """
    print(f"Fetching weekly (from {WEEKLY_START})…")
    weekly = fd.build_dataset("1wk", WEEKLY_START, "weekly")
    weekly_errors = fd.sanity_check(weekly, "1wk", now=today)
    if weekly_errors:
        print("Weekly history failed sanity checks.")
        for err in weekly_errors:
            print(f"  ! {err}")
        sys.exit(1)
    print(f"Fetching daily (from {daily_start.isoformat()})…")
    daily = fd.build_dataset("1d", daily_start.isoformat(), "daily")
    daily_errors = fd.sanity_check(daily, "1d", now=today)
    if daily_errors:
        print("Daily history failed; backfill needs daily bars so a non-Monday has a session.")
        for err in daily_errors:
            print(f"  ! {err}")
        sys.exit(1)
    seen = {datetime.date.fromisoformat(day).weekday() for day in daily["dates"]}
    missing = [name for i, name in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri")) if i not in seen]
    if missing:
        sys.exit(
            f"daily bars are missing {', '.join(missing)}; "
            "refusing to backfill a Monday-only calendar"
        )
    ant_first = _log_ant(daily)
    print(
        f"history: weekly {weekly['start']} → {weekly['end']} ({len(weekly['dates'])} Mondays), "
        f"daily {daily['start']} → {daily['end']} ({len(daily['dates'])} sessions)"
    )
    return {
        "meta": {
            "source": "finance.yahoo.com",
            "interval": "dual",
            "generated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "backfill": True,
        },
        "weekly": _pack(weekly),
        "daily": _pack(daily),
    }, ant_first


def _fetch_start(start, today):
    if _is_auto(start):
        first = ca.retention_cutoff(today)
    else:
        first = datetime.date.fromisoformat(_parse_day(str(start).strip(), "--start"))
    earliest = min(first, ca.retention_cutoff(today))
    return earliest - datetime.timedelta(days=DAILY_LOOKBACK_DAYS)


def _rev(repo, ref):
    proc = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", ref],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _guard_main(repo, before):
    after = _rev(repo, "refs/heads/main")
    if before != after:
        sys.exit(f"backfill moved refs/heads/main ({before} -> {after})")


def _message(made, start, end, capped, limit_bytes):
    days = sorted({row["day"] for row in made})
    if len(days) == 1:
        subject = f"backfill share cards for {days[0]}"
    else:
        subject = f"backfill share cards for {start} through {end}"
    stopped = ""
    if capped is not None:
        stopped = (
            f"Stopped before {capped.day} {capped.range_key} {capped.agg} "
            f"so the branch stays under the {limit_bytes / 1e6:.0f} MB limit.\n"
        )
    return (
        f"{subject}\n\n"
        f"{len(made)} new cards. Existing cards were not re-rendered.\n"
        f"Drawn from current data and the current card code.\n"
        f"{stopped}"
        f"{rc.compress_report()}\n"
    )


def backfill(repo, origin, *, push, start=None, end=None, today=None, data=None, limit_bytes=None):
    repo = Path(repo)
    origin = (origin or rc.SITE).rstrip("/")
    if today is None:
        today = datetime.datetime.now(datetime.timezone.utc).date()
    elif isinstance(today, str):
        today = datetime.date.fromisoformat(_parse_day(today, "--today"))
    if limit_bytes is None:
        limit_bytes = ca.LIMIT_BYTES
    if limit_bytes <= 0:
        sys.exit(f"--limit-bytes must be positive, got {limit_bytes}")

    started = time.perf_counter()
    ant_first = None
    if data is None:
        fetched, ant_first = load_history(_fetch_start(start, today), today)
        data = fetched
    else:
        ant_first = _log_ant(data.get("daily") or {})
    _require_packs(data)
    fetched_s = time.perf_counter() - started
    rc.reset_compress_stats()
    main_before = _rev(repo, "refs/heads/main")

    with ca.cards_worktree(repo) as wt:
        seeded = earliest_seeded(complete_days(wt.path), rc.calendar_dates(data))
        start, end = resolve_bounds(start, end, today, seeded)
        days = trading_days(data, start, end)
        missing, present = count_slots(wt.path, days) if days else (0, 0)
        minutes, megabytes = plan_for(missing)
        print(
            f"plan: a full retention backfill is about {PLAN_CARDS} cards, "
            f"~{PLAN_MINUTES} min, ~{PLAN_MB} MB"
        )
        if days:
            print(
                f"range: {start} → {end} ({len(days)} trading days, {days[0]} → {days[-1]})"
            )
        else:
            print(f"range: {start} → {end} (no trading days)")
        if seeded:
            print(f"earliest seeded date: {seeded}")
        else:
            print("earliest seeded date: none")
        print(
            f"this run: {missing} cards to draw, {present} slots already frozen "
            f"({_fmt_span(minutes)}, ~{megabytes:.0f} MB at the planning rate)"
        )

        capped = None
        render_started = time.perf_counter()
        if missing:
            try:
                made = ca.render_missing(data, wt.path, origin, days, limit_bytes=limit_bytes)
            except ca.CardsCapError as exc:
                capped = exc
                made = list(exc.made)
                ca.delete_unreferenced_pngs(wt.path)
                print(exc)
        else:
            made = []
            print("no new cards; existing snapshots were left as they were")
        render_s = time.perf_counter() - render_started

        ca.assert_tree_shape(wt.path)
        stats = ca.dir_stats(wt.path)
        if stats["bytes"] > limit_bytes:
            sys.exit(
                f"refusing to push: cards branch is {stats['bytes'] / 1e6:.2f} MB "
                f"({stats['bytes']} bytes), over the {limit_bytes / 1e6:.0f} MB limit. "
                "Nothing was pushed."
            )

        sha = None
        if made and push:
            sha = ca.commit_worktree(wt.path, _message(made, start, end, capped, limit_bytes))
            if not sha:
                sys.exit("rendered cards but the worktree had nothing to commit")
            ca.push_cards(wt.path, sha, force=False)
            _guard_main(repo, main_before)
        elif made:
            print(f"rendered {len(made)} cards into the worktree only; pass --push to commit them on {ca.CARDS_BRANCH}")
        elif not wt.existed:
            print("no cards branch yet and nothing new to commit")

        elapsed = time.perf_counter() - started
        _report(
            made, stats, start, end, days, missing, present, minutes, megabytes,
            fetched_s, render_s, elapsed, sha, capped, limit_bytes, ant_first,
        )
        if capped is not None:
            if sha:
                print(f"pushed {sha} with the {len(made)} cards that fit; the branch is under the cap")
            else:
                print("cards branch was not updated")
            sys.exit(str(capped))

    _guard_main(repo, main_before)
    ca.enforce_limit(stats["bytes"], "cards branch", limit=limit_bytes)
    return {
        "new": made,
        "sha": sha,
        "cards": stats,
        "start": start,
        "end": end,
        "days": days,
        "missing": missing,
        "present": present,
        "elapsed": elapsed,
        "report": rc.compress_report(),
        "ant_first": ant_first,
    }


def _report(
    made, stats, start, end, days, missing, present, minutes, megabytes,
    fetched_s, render_s, elapsed, sha, capped, limit_bytes, ant_first,
):
    per = (render_s / len(made)) if made else 0
    projected = (PLAN_CARDS * per / 60) if per else PLAN_MINUTES
    print(
        f"runtime: fetch {fetched_s:.0f}s, render {render_s:.0f}s, "
        f"total {elapsed:.0f}s ({elapsed / 60:.1f} min)"
    )
    if made:
        print(f"measured: {per:.2f}s/card; {PLAN_CARDS} cards would be ~{projected:.0f} min at this rate")
    print(
        f"cards branch: {stats['bytes'] / 1e6:.2f} MB, "
        f"{stats['pngs']} pngs, {stats['stubs']} stubs"
    )
    rows = [
        ("Range", f"{start} → {end}"),
        ("Trading days", str(len(days))),
        ("New cards", str(len(made))),
        ("Slots already frozen", str(present)),
        ("Plan", f"~{PLAN_CARDS} cards, ~{PLAN_MINUTES} min, ~{PLAN_MB} MB"),
        ("This run, planning rate", f"{_fmt_span(minutes)}, ~{megabytes:.0f} MB for {missing} cards"),
        ("Fetch", f"{fetched_s:.0f}s"),
        ("Render", f"{render_s:.0f}s"),
        ("Total runtime", f"{elapsed / 60:.1f} min"),
        ("Compression", rc.compress_report()),
        ("Cards branch", ca._fmt_stats(stats)),
        ("PNGs on the branch", f"{stats['pngs']} ({stats['png_bytes'] / 1e6:.2f} MB)"),
        ("Stubs on the branch", f"{stats['stubs']} ({stats['stub_bytes'] / 1e6:.2f} MB)"),
        ("Commit", sha or "nothing to commit"),
        ("Limit", f"{limit_bytes / 1e6:.0f} MB"),
    ]
    if per:
        rows.append(("Measured full-window time", f"~{projected:.0f} min"))
    if ant_first:
        rows.append(("ANT first daily close", ant_first))
    if capped is not None:
        rows.insert(4, ("Stopped before", f"{capped.day} {capped.range_key} {capped.agg}"))
    ca.write_summary("Backfill frozen share cards", rows)


def _unit_tests():
    today = datetime.date(2026, 12, 8)
    _expect(ca.retention_cutoff(today).isoformat() == "2023-12-08", "default start drifted")
    _expect(ca.retention_cutoff(datetime.date(2024, 2, 29)).isoformat() == "2021-02-28", "leap day start")
    days = ["2024-12-02", "2024-12-03", "2024-12-04", "2024-12-05"]
    _expect(earliest_seeded(set(), days) is None, "empty seed")
    _expect(earliest_seeded({"2024-12-04", "2024-12-05"}, days) == "2024-12-04", "suffix")
    _expect(
        earliest_seeded({"2024-12-02", "2024-12-04", "2024-12-05"}, days) == "2024-12-04",
        "a gap must not pull the seeded date backward",
    )
    _expect(earliest_seeded(set(days), days) == days[0], "full suffix")
    _expect(earliest_seeded({"2024-12-02", "2024-12-03"}, days) == "2024-12-02", "open tail")
    _expect(earliest_seeded({"2026-12-07"}, ["2026-12-04"]) == "2026-12-07", "frozen day off the calendar")
    start, end = resolve_bounds("auto", "auto", today, "2026-11-09")
    _expect((start, end) == ("2023-12-08", "2026-11-09"), (start, end))
    start, end = resolve_bounds(" AUTO ", None, today, None)
    _expect((start, end) == ("2023-12-08", "2026-12-08"), (start, end))
    start, end = resolve_bounds("2024-12-02", "2024-12-06", today, "2026-11-09")
    _expect((start, end) == ("2024-12-02", "2024-12-06"), (start, end))
    _expect(plan_for(9000) == (35, 540), plan_for(9000))
    _expect(plan_for(0) == (0.0, 0.0), plan_for(0))
    _expect(_fetch_start("2024-12-02", today) == datetime.date(2023, 12, 8) - datetime.timedelta(days=DAILY_LOOKBACK_DAYS), "lookback")
    _expect(_fetch_start("2020-01-02", today).isoformat() < "2020-01-02", "an earlier start extends the fetch")
    try:
        resolve_bounds("2024-12-08", "2024-12-01", today, None)
    except SystemExit as exc:
        _expect("after" in str(exc), exc)
    else:
        sys.exit("an inverted range was accepted")
    try:
        resolve_bounds("12/04/2024", "auto", today, "2024-12-06")
    except SystemExit as exc:
        _expect("YYYY-MM-DD" in str(exc), exc)
    else:
        sys.exit("a non-ISO date was accepted")
    print("unit checks ok")


def _walk(n, start, end):
    if n == 1:
        return [start]
    return [round(start + (end - start) * i / (n - 1), 4) for i in range(n)]


def _aligned(dates, ant_from):
    n = len(dates)
    series = {tk: _walk(n, 100, 140) for tk, _ in rc.COMPANIES if tk != "ANT"}
    ant = [None] * n
    if ant_from is not None:
        for i in range(ant_from, n):
            ant[i] = round(80 + i, 4)
    series["ANT"] = ant
    benches = {tk: _walk(n, 1000, 1120) for tk, *_ in rc.BENCHES}
    return {"dates": list(dates), "series": series, "benches": benches}


def _ant_index(dates, iso):
    for i, day in enumerate(dates):
        if day >= iso:
            return i
    sys.exit(f"{iso} is after the fixture calendar")


def _fixture_pair():
    """A short production-shaped file, and a daily history that names an old Wednesday.

    ANT's first daily close and its first weekly close are the same listing
    week, which is the page's short-history rule.
    """
    short_daily = rc._weekdays(datetime.date(2026, 12, 7), 30)
    short_weekly = rc._mondays(datetime.date(2026, 11, 30), 100)
    short = {
        "daily": _aligned(short_daily, _ant_index(short_daily, "2026-11-19")),
        "weekly": _aligned(short_weekly, _ant_index(short_weekly, "2026-11-16")),
    }
    long_daily = rc._weekdays(datetime.date(2026, 12, 7), 550)
    long_weekly = rc._mondays(datetime.date(2026, 11, 30), 160)
    long = {
        "daily": _aligned(long_daily, _ant_index(long_daily, "2026-11-19")),
        "weekly": _aligned(long_weekly, _ant_index(long_weekly, "2026-11-16")),
    }
    return short, long


def _simulate():
    """Seed one recent day, backfill an old week, rerun, then hit the cap.

    The remote is a temporary bare repo. Nothing leaves the machine.
    """
    short, long = _fixture_pair()
    wednesday = "2024-12-04"
    _expect(datetime.date.fromisoformat(wednesday).weekday() == 2, "fixture Wednesday drifted")
    _expect(wednesday not in rc.calendar_dates(short), "the short file names the old Wednesday")
    _expect(
        wednesday not in ca.dates_within_retention(short, datetime.date(2026, 12, 7)),
        "retention would already have stubbed the Wednesday",
    )
    _expect(wednesday in rc.calendar_dates(long), "long daily history dropped the Wednesday")
    model = rc.build_view(long, "1M", "combined", asof=wednesday)
    _expect(model["dates"][-1] == wednesday, model["dates"][-1])
    _expect(model["member_count"] == 6, model["member_count"])
    _expect(
        model["exclusion_note"] == "ANT not in the 1M average: listed Nov 19, 2026",
        model["exclusion_note"],
    )
    _expect("Nov 19, 2026" in model["description"], model["description"])
    _expect("through 4 Dec 2024." in model["description"], model["description"])

    root = Path(tempfile.mkdtemp(prefix="backfill-sim-"))
    print(f"simulate: {root}")
    try:
        bare = root / "origin.git"
        runner = root / "runner"
        ca.run(["git", "init", "--bare", "-q", "-b", "main", str(bare)])
        ca.run(["git", "init", "-q", "-b", "main", str(runner)])
        ca.run(["git", "-C", str(runner), "remote", "add", "origin", str(bare)])
        shutil.copy(Path(__file__).resolve().parent / "index.html", runner / "index.html")
        (runner / "README.md").write_text("main\n", encoding="utf-8")
        ca.run(["git", "-C", str(runner), "add", "index.html", "README.md"])
        ca._commit(runner, "initial")
        ca.run(["git", "-C", str(runner), "push", "-u", "origin", "main"])
        main_sha = ca._rev(bare, "refs/heads/main")

        data_path = runner / "data.json"
        data_path.write_text(json.dumps(short), encoding="utf-8")
        seeded = ca.publish(runner, data_path, runner / "_site", rc.SITE, push=True, seed_days=1)
        _expect(seeded["sha"], "the seed did not commit")
        _expect(ca._rev(bare, "refs/heads/main") == main_sha, "seeding moved main")
        seed_sha = ca._rev(bare, ca.CARDS_REF)

        snap = root / "snap"
        ca.run(["git", "clone", "-q", "-b", ca.CARDS_BRANCH, str(bare), str(snap)])
        _expect(not (snap / "s" / wednesday / "1M-combined" / "index.html").exists(), "Wednesday was seeded")
        frozen = {path.name: path.read_bytes() for path in snap.glob("og-2026-12-07-*.png")}
        _expect(len(frozen) == 12, f"seed pngs {len(frozen)}")

        first = backfill(
            runner, rc.SITE, push=True, data=long,
            start="2024-12-02", end="2024-12-06",
            today=datetime.date(2026, 12, 8),
        )
        _expect(len(first["new"]) == 5 * len(rc.RANGES) * len(rc.AGGS), len(first["new"]))
        _expect(first["sha"] and first["sha"] != seed_sha, "backfill did not add a commit")
        _expect(ca._rev(bare, "refs/heads/main") == main_sha, "backfill moved main")
        _expect(ca.run(["git", "-C", str(bare), "rev-parse", f"{ca.CARDS_BRANCH}^"]).stdout.strip() == seed_sha, "backfill was not one commit on the seed")
        _expect(ca.run(["git", "-C", str(bare), "rev-list", "--count", ca.CARDS_BRANCH]).stdout.strip() == "2", "backfill rewrote history")
        subject = ca.run(["git", "-C", str(bare), "log", "-1", "--format=%s", ca.CARDS_REF]).stdout.strip()
        _expect(subject.startswith("backfill share cards for 2024-12-02"), subject)

        ca.run(["git", "-C", str(snap), "fetch", "-q", "origin"])
        ca.run(["git", "-C", str(snap), "reset", "--hard", "-q", f"origin/{ca.CARDS_BRANCH}"])
        for name, blob in frozen.items():
            _expect((snap / name).read_bytes() == blob, f"backfill redrew {name}")
        stub = (snap / "s" / wednesday / "1M-combined" / "index.html").read_text(encoding="utf-8")
        title = model["title"].replace("&", "&amp;").replace('"', "&quot;")
        _expect(f'property="og:title" content="{title}"' in stub, "og:title")
        _expect(f'property="og:url" content="{rc.SITE}/s/{wednesday}/1M-combined/"' in stub, "og:url")
        _expect("through 4 Dec 2024." in stub, "stub lost the as-of date")
        _expect("listed Nov 19, 2026" in stub, "stub lost the short-history note")
        image = re.search(r'property="og:image" content="([^"]+)"', stub)
        _expect(image, "og:image")
        name = image.group(1).rsplit("/", 1)[-1]
        _expect(name.startswith(f"og-{wednesday}-1M-combined-"), name)
        _expect(image.group(1) == f"{rc.SITE}/{name}", image.group(1))
        png = (snap / name).read_bytes()
        _expect(png.startswith(b"\x89PNG"), "card is not a png")
        _expect(len(list((snap / "s" / wednesday).glob("*/index.html"))) == 12, "Wednesday is missing a slot")
        _expect("og-neutral.png" not in stub, "Wednesday points at the neutral card")

        ca.assemble_site(data_path, runner / "_site", snap, runner / "index.html", rc.SITE)
        published = runner / "_site" / "s" / wednesday / "1M-combined" / "index.html"
        _expect(published.is_file(), "deploy would still 404 the old Wednesday")
        _expect(published.read_text(encoding="utf-8") == stub, "assemble rewrote the frozen Wednesday")
        page = (runner / "_site" / "index.html").read_text(encoding="utf-8")
        _expect('const CARD_ARCHIVE_START="2024-12-02";' in page, "archive start did not include the backfill")

        held = ca._rev(bare, ca.CARDS_REF)
        second = backfill(
            runner, rc.SITE, push=True, data=long,
            start="2024-12-02", end="2024-12-06",
            today=datetime.date(2026, 12, 8),
        )
        _expect(second["new"] == [], f"rerun drew cards: {second['new'][:3]}")
        _expect(second["sha"] is None, "rerun committed")
        _expect(ca._rev(bare, ca.CARDS_REF) == held, "rerun moved the cards branch")
        _expect(ca._rev(bare, "refs/heads/main") == main_sha, "rerun moved main")

        limit = ca.dir_stats(snap)["bytes"] + 1
        try:
            backfill(
                runner, rc.SITE, push=True, data=long,
                start="2024-12-09", end="2024-12-09",
                today=datetime.date(2026, 12, 8),
                limit_bytes=limit,
            )
        except SystemExit as exc:
            _expect("over the" in str(exc) and "2024-12-09" in str(exc), exc)
        else:
            sys.exit("the byte cap did not stop the run")
        _expect(ca._rev(bare, ca.CARDS_REF) == held, "a run over the cap pushed")
        _expect(ca._rev(bare, "refs/heads/main") == main_sha, "the cap run moved main")
        _expect(not (snap / "s" / "2024-12-09" / "1M-combined" / "index.html").exists(), "cap wrote a stub into the tree we kept")
        print("simulate ok")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def self_test():
    _unit_tests()
    _simulate()
    print("self-test ok")


def main():
    parser = argparse.ArgumentParser(description="Backfill frozen share cards onto the cards branch.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("self-test", help="Offline checks, including a one-week fill and a no-op rerun.")

    cmd = sub.add_parser("backfill", help="Draw missing dated cards and commit them on refs/heads/cards.")
    cmd.add_argument("--start", default=None, help="YYYY-MM-DD, or auto. Default: today minus 3 years.")
    cmd.add_argument("--end", default=None, help="YYYY-MM-DD, or auto. Default: earliest date already seeded.")
    cmd.add_argument("--repo", default=".")
    cmd.add_argument("--origin", default=rc.SITE)
    cmd.add_argument("--today", default=None, help="YYYY-MM-DD. Defaults to today's UTC date.")
    cmd.add_argument("--data", default=None, help="Use this JSON file instead of fetching Yahoo.")
    cmd.add_argument("--limit-bytes", type=int, default=None, help=f"Stop before the tree passes this many bytes. Default {ca.LIMIT_BYTES}.")
    cmd.add_argument("--push", action="store_true", help="Fast-forward refs/heads/cards. Not a force-push.")

    args = parser.parse_args()
    if args.cmd == "self-test":
        self_test()
    elif args.cmd == "backfill":
        data = None
        if args.data:
            path = Path(args.data)
            if not path.is_file():
                sys.exit(f"missing {path}")
            data = json.loads(path.read_text(encoding="utf-8"))
        backfill(
            args.repo, args.origin, push=args.push, start=args.start, end=args.end,
            today=args.today, data=data, limit_bytes=args.limit_bytes,
        )
    else:
        sys.exit(f"unknown command {args.cmd}")


if __name__ == "__main__":
    main()

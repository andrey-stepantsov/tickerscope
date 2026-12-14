#!/usr/bin/env python3
"""Freeze dated share cards on an orphan branch named `cards`.

GitHub Pages has no durable disk of its own: whatever a deploy does not put
in the artifact is gone. X also caches a preview by URL, so a card has to
stay the bytes it had on the day it was shared. This module is the piece
that remembers them.

The `cards` branch is not a parent of main and it is never deployed by
itself. Each publish renders a (date, range, agg) card only when that stub
is missing, compresses the PNG, and commits the new files. Files already on
the branch are not opened for drawing. The Pages artifact is main's app,
a fresh data.json, the twelve latest undated stubs, plus this branch.

A trading day in the last three years with no frozen card still gets a stub
in the artifact, pointing at the neutral card, so the URL is HTTP 200
instead of the 404 page. The weekly prune deletes PNGs older than three
years, points those stubs at the neutral card, and force-pushes a single
new commit to refs/heads/cards only. That is the only force-push.

Usage:
    python3 cards_archive.py self-test
    python3 cards_archive.py publish --data data.json --site _site --push
    python3 cards_archive.py prune --push
    python3 cards_archive.py measure --data data.json --site _site

backfill_cards.py fills dates older than the deploy seed. It draws with
render_missing, compresses with the same pngquant settings, and pushes one
commit to this same branch.
"""
import argparse
import datetime
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import render_card as rc

CARDS_BRANCH = "cards"
CARDS_REF = "refs/heads/cards"
# Decimal megabytes, the unit the 900 MB cap is written in.
LIMIT_BYTES = 900 * 1000 * 1000
NEUTRAL_PNG = "og-neutral.png"
GIT_NAME = "github-actions[bot]"
GIT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"

# What the orphan branch is allowed to hold. Anything else aborts the commit.
ALLOWED = re.compile(
    r"^(?:"
    r"og-(\d{4}-\d{2}-\d{2})-(1M|3M|6M|1Y|3Y|10Y)-(combined|individual)-[0-9a-f]{10}\.png"
    r"|s/(\d{4}-\d{2}-\d{2})/(1M|3M|6M|1Y|3Y|10Y)-(combined|individual)/index\.html"
    r")$"
)
PNG_RE = re.compile(
    r"^og-(\d{4}-\d{2}-\d{2})-(1M|3M|6M|1Y|3Y|10Y)-(combined|individual)-[0-9a-f]{10}\.png$"
)
# Same name, matched inside a stub. PNG_RE is anchored so it only fits a path.
PNG_IN_HTML = re.compile(
    r"og-(\d{4}-\d{2}-\d{2})-(?:1M|3M|6M|1Y|3Y|10Y)-(?:combined|individual)-[0-9a-f]{10}\.png"
)
ARCHIVE_START_RE = re.compile(r'const CARD_ARCHIVE_START="(?:\d{4}-\d{2}-\d{2})?";')


def _redact(text):
    """Drop credentials if a failed git command echoes its remote URL or auth header."""
    text = re.sub(r"https://[^/\s@]+@", "https://", text or "")
    return re.sub(r"(?i)(authorization:\s*basic\s+)\S+", r"\1***", text)


def _git_env():
    env = os.environ.copy()
    # Never block on a username prompt. A push with no credentials should
    # fail instead of waiting.
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run(cmd, cwd=None):
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=_git_env())
    if proc.returncode != 0:
        shown = _redact(" ".join(cmd))
        sys.exit(
            f"command failed ({proc.returncode}): {shown}\n"
            f"{_redact(proc.stdout)}{_redact(proc.stderr)}"
        )
    return proc


def cards_refspec(sha):
    """The only refspec this program will push."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        sys.exit(f"refusing to push {sha!r}; expected a commit sha to {CARDS_REF}")
    refspec = f"{sha}:{CARDS_REF}"
    if refspec.split(":", 1)[1] != CARDS_REF:
        sys.exit(f"refusing to push {refspec}")
    return refspec


def push_cards(repo, sha, *, force):
    refspec = cards_refspec(sha)
    cmd = ["git", "-C", str(repo), "push"]
    if force:
        cmd.append("--force")
    cmd += ["origin", refspec]
    # The remote URL stays in git config, not in this line.
    print("git push " + ("--force " if force else "") + f"origin {refspec}")
    run(cmd)


def git_identity():
    return ["-c", f"user.name={GIT_NAME}", "-c", f"user.email={GIT_EMAIL}", "-c", "commit.gpgsign=false"]


def retention_cutoff(day):
    """The oldest date that is still kept. Anything earlier is older than 3 years.

    29 February lands on 28 February three years back.
    """
    if not isinstance(day, datetime.date):
        sys.exit(f"retention cutoff expected a date, got {day!r}")
    try:
        return day.replace(year=day.year - 3)
    except ValueError:
        return day.replace(year=day.year - 3, day=28)


def fetch_cards(repo):
    """Update the remote-tracking ref. True when origin already has the branch.

    The leading + accepts the weekly force-push. It updates only the local
    remote-tracking ref; it does not push.
    """
    proc = subprocess.run(
        ["git", "-C", str(repo), "fetch", "origin", f"+{CARDS_REF}:refs/remotes/origin/{CARDS_BRANCH}"],
        capture_output=True,
        text=True,
        env=_git_env(),
    )
    if proc.returncode == 0:
        return True
    err = _redact((proc.stderr or "") + (proc.stdout or ""))
    if "couldn't find remote ref" in err or "Could not find remote ref" in err:
        print("cards branch does not exist yet; this run seeds it")
        return False
    sys.exit(f"git fetch of the cards branch failed:\n{err}")


class _Worktree:
    def __init__(self, repo):
        self.repo = Path(repo).resolve()
        # worktree add refuses a path that already exists, so keep the parent
        # and let git create the directory.
        self.parent = Path(tempfile.mkdtemp(prefix="cards-wt-"))
        self.path = self.parent / "wt"
        self.added = False
        self.local_branch = None
        self.existed = False

    def open(self):
        self.existed = fetch_cards(self.repo)
        if self.existed:
            run(["git", "-C", str(self.repo), "worktree", "add", "--detach", str(self.path), f"origin/{CARDS_BRANCH}"])
            self.added = True
            return
        run(["git", "-C", str(self.repo), "worktree", "add", "--detach", str(self.path), "HEAD"])
        self.added = True
        # Orphan so the first commit does not carry main's tree as a parent.
        # The branch name is local and deleted with the worktree.
        self.local_branch = "cards-new"
        run(["git", "-C", str(self.path), "checkout", "--orphan", self.local_branch])
        run(["git", "-C", str(self.path), "rm", "-rf", "."])

    def close(self):
        if self.added:
            subprocess.run(
                ["git", "-C", str(self.repo), "worktree", "remove", "--force", str(self.path)],
                capture_output=True,
                text=True,
            )
        if self.local_branch:
            subprocess.run(
                ["git", "-C", str(self.repo), "branch", "-D", self.local_branch],
                capture_output=True,
                text=True,
            )
        shutil.rmtree(self.parent, ignore_errors=True)


class cards_worktree:
    def __init__(self, repo):
        self.wt = _Worktree(repo)

    def __enter__(self):
        try:
            self.wt.open()
        except BaseException:
            self.wt.close()
            raise
        return self.wt

    def __exit__(self, exc_type, exc, tb):
        self.wt.close()
        return False


def assert_tree_shape(root):
    bad = []
    for path in Path(root).rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        if not ALLOWED.match(rel):
            bad.append(rel)
    if bad:
        listed = "\n".join(bad[:20])
        sys.exit(f"unexpected file on the cards branch:\n{listed}")


def iter_stubs(root):
    root = Path(root)
    for path in root.glob("s/*/*/index.html"):
        rel = path.relative_to(root).as_posix()
        if ALLOWED.match(rel):
            yield path


def neutral_model(range_key, agg):
    return {
        "range": range_key,
        "agg": agg,
        "title": rc.NEUTRAL_TITLE,
        "description": rc.NEUTRAL_DESCRIPTION,
        "alt": rc.NEUTRAL_ALT,
    }


def archived_png_name(day, range_key, agg, blob):
    digest = hashlib.sha256(blob).hexdigest()[:10]
    return f"og-{day}-{range_key}-{agg}-{digest}.png"


def referenced_pngs(root):
    names = set()
    for stub in iter_stubs(root):
        text = stub.read_text(encoding="utf-8")
        names.update(re.findall(r"og-[A-Za-z0-9.-]+\.png", text))
    return names


def delete_unreferenced_pngs(root):
    """Drop a PNG no stub points at. A crashed render can leave one behind."""
    used = referenced_pngs(root)
    removed = 0
    for png in Path(root).glob("og-*.png"):
        if png.name in used:
            continue
        if not PNG_RE.match(png.name):
            continue
        png.unlink()
        removed += 1
        print(f"removed unreferenced {png.name}")
    return removed


class CardsCapError(Exception):
    """Raised before a write that would pass the byte cap.

    Cards already written in this call stay on disk. The one that would have
    crossed the cap is not written.
    """

    def __init__(self, message, made, day, range_key, agg, projected):
        super().__init__(message)
        self.made = made
        self.day = day
        self.range_key = range_key
        self.agg = agg
        self.projected = projected


def render_missing(data, dest, origin, days, *, limit_bytes=None):
    """Draw slots that have no stub yet. An existing stub is left byte-for-byte.

    `limit_bytes` stops the run before the tree would pass that size. The
    card that would cross it is not written.
    """
    dest = Path(dest)
    delete_unreferenced_pngs(dest)
    made = []
    origin = origin.rstrip("/")
    used = dir_stats(dest)["bytes"]
    started = time.perf_counter()
    for day in days:
        for range_key in rc.RANGES:
            for agg in rc.AGGS:
                stub = dest / "s" / day / f"{range_key}-{agg}" / "index.html"
                if stub.is_file():
                    continue
                model = rc.build_view(data, range_key, agg, asof=day)
                image = rc.draw_card(model)
                if image.size != (rc.W, rc.H):
                    sys.exit(f"{day} {range_key} {agg} card is {image.size}, expected {(rc.W, rc.H)}")
                raw, small, method = rc.compress_png(image)
                name = archived_png_name(day, range_key, agg, small)
                page = rc.stub_html(model, f"{origin}/{name}", origin, asof=day)
                stub_n = len(page.encode("utf-8"))
                projected = used + len(small) + stub_n
                if limit_bytes is not None and projected > limit_bytes:
                    raise CardsCapError(
                        (
                            f"stopping before {day} {range_key} {agg}: "
                            f"writing it would make the cards branch {projected / 1e6:.2f} MB, "
                            f"over the {limit_bytes / 1e6:.0f} MB limit. "
                            f"{len(made)} cards drawn in this run stay under the cap; "
                            f"this slot was not written."
                        ),
                        list(made),
                        day,
                        range_key,
                        agg,
                        projected,
                    )
                rc.note_compress(len(raw), len(small), method)
                (dest / name).write_bytes(small)
                rc._write_stub(dest, model, f"{origin}/{name}", origin, asof=day)
                used = projected
                made.append({
                    "day": day,
                    "range": range_key,
                    "agg": agg,
                    "raw": len(raw),
                    "small": len(small),
                    "method": method,
                    "file": name,
                })
                print(f"freeze {day} {range_key} {agg}: {model['headline']}")
                if len(made) % 120 == 0:
                    elapsed = time.perf_counter() - started
                    print(
                        f"progress: {len(made)} new cards in {elapsed:.0f}s, "
                        f"tree {used / 1e6:.1f} MB"
                    )
    delete_unreferenced_pngs(dest)
    return made


def freeze_message(made):
    days = sorted({row["day"] for row in made})
    if len(days) == 1:
        subject = f"freeze share cards for {days[0]}"
    else:
        subject = f"freeze share cards for {days[0]} through {days[-1]}"
    return (
        f"{subject}\n\n"
        f"{len(made)} new cards. Existing cards were not re-rendered.\n"
        f"{rc.compress_report()}\n"
    )


def commit_worktree(wt, message):
    run(["git", "-C", str(wt), "add", "-A"])
    if not run(["git", "-C", str(wt), "status", "--porcelain"]).stdout.strip():
        return None
    run(["git", "-C", str(wt), *git_identity(), "commit", "-m", message])
    return run(["git", "-C", str(wt), "rev-parse", "HEAD"]).stdout.strip()


def dir_stats(root):
    files = []
    for path in Path(root).rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        files.append(path)
    pngs = [p for p in files if p.suffix == ".png"]
    stubs = [p for p in files if p.name == "index.html"]
    return {
        "bytes": sum(p.stat().st_size for p in files),
        "files": len(files),
        "pngs": len(pngs),
        "png_bytes": sum(p.stat().st_size for p in pngs),
        "stubs": len(stubs),
        "stub_bytes": sum(p.stat().st_size for p in stubs),
    }


def enforce_limit(nbytes, label, limit=LIMIT_BYTES):
    if nbytes > limit:
        sys.exit(
            f"{label} is {nbytes / 1e6:.2f} MB ({nbytes} bytes), "
            f"over the {limit / 1e6:.0f} MB limit"
        )
    print(f"{label}: {nbytes / 1e6:.2f} MB ({nbytes} bytes), limit {limit / 1e6:.0f} MB")


def write_summary(title, rows):
    lines = [f"## {title}", "", "| | |", "|---|---|"]
    for key, value in rows:
        lines.append(f"| {key} | {value} |")
    text = "\n".join(lines) + "\n"
    print(text, end="")
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n" + text)


def _fmt_stats(stats):
    return f"{stats['bytes'] / 1e6:.2f} MB, {stats['files']} files"


def stamp_archive_start(html_text, day):
    if day and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        sys.exit(f"bad archive start {day!r}")
    replacement = f'const CARD_ARCHIVE_START="{day}";'
    stamped, count = ARCHIVE_START_RE.subn(replacement, html_text, count=1)
    if count != 1:
        sys.exit('index.html is missing const CARD_ARCHIVE_START="";')
    return stamped


def earliest_real_day(cards_dir):
    """Earliest share date whose stub still points at a frozen PNG."""
    days = []
    for stub in iter_stubs(cards_dir):
        text = stub.read_text(encoding="utf-8")
        if not PNG_IN_HTML.search(text):
            continue
        days.append(stub.parts[-3])
    return min(days) if days else ""


def overlay_cards(site, cards_dir):
    cards_dir = Path(cards_dir)
    copied = 0
    for path in cards_dir.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(cards_dir).as_posix()
        if not ALLOWED.match(rel):
            continue
        dest = Path(site) / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
        copied += 1
    return copied


def ensure_stable_neutral(site):
    found = sorted(Path(site).glob("og-neutral-*.png"))
    if len(found) != 1:
        sys.exit(f"expected one generated neutral card, found {[p.name for p in found]}")
    dest = Path(site) / NEUTRAL_PNG
    shutil.copy2(found[0], dest)
    return dest


def dates_within_retention(data, anchor):
    dates = rc.calendar_dates(data)
    if not dates:
        return []
    if anchor is None:
        anchor = datetime.date.fromisoformat(dates[-1])
    cutoff = retention_cutoff(anchor).isoformat()
    return [day for day in dates if day >= cutoff]


def fill_neutral_stubs(site, data, origin, anchor):
    """HTTP 200 stubs for trading days in the retention window that have no card.

    These are not committed. A frozen stub, or one already rewritten to the
    neutral card, is left untouched.
    """
    origin = origin.rstrip("/")
    neutral_url = f"{origin}/{NEUTRAL_PNG}"
    written = 0
    for day in dates_within_retention(data, anchor):
        for range_key in rc.RANGES:
            for agg in rc.AGGS:
                dest = Path(site) / "s" / day / f"{range_key}-{agg}" / "index.html"
                if dest.is_file():
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                page = rc.stub_html(neutral_model(range_key, agg), neutral_url, origin, asof=day)
                dest.write_text(page, encoding="utf-8")
                written += 1
    return written


def assemble_site(data_path, site, cards_dir, html_src, origin):
    site = Path(site)
    if site.exists():
        shutil.rmtree(site)
    site.mkdir(parents=True)
    shutil.copy(html_src, site / "index.html")
    shutil.copy(data_path, site / "data.json")
    data = json.loads(Path(data_path).read_text(encoding="utf-8"))
    # Latest twelve cards and the 404 page. Dated history comes from the branch.
    rc.write_site(data, site, site / "index.html", origin, history_days=0)
    copied = overlay_cards(site, cards_dir)
    ensure_stable_neutral(site)
    anchor = None
    dates = rc.calendar_dates(data)
    if dates:
        anchor = datetime.date.fromisoformat(dates[-1])
    filled = fill_neutral_stubs(site, data, origin, anchor)
    start = earliest_real_day(cards_dir)
    html_path = site / "index.html"
    html_path.write_text(stamp_archive_start(html_path.read_text(encoding="utf-8"), start), encoding="utf-8")
    print(f"assembled _site from the cards branch ({copied} archived files, {filled} neutral stubs)")
    return {"copied": copied, "filled": filled, "archive_start": start}


def point_stub_at_neutral(stub, origin, neutral_url):
    slug = stub.parts[-2]
    range_key, agg = slug.split("-", 1)
    day = stub.parts[-3]
    if range_key not in rc.RANGES or agg not in rc.AGGS:
        sys.exit(f"cannot rewrite {stub}")
    page = rc.stub_html(neutral_model(range_key, agg), neutral_url, origin, asof=day)
    stub.write_text(page, encoding="utf-8")


def prune_tree(root, today, origin):
    cutoff = retention_cutoff(today).isoformat()
    neutral_url = f"{origin.rstrip('/')}/{NEUTRAL_PNG}"
    rewritten = 0
    for stub in list(iter_stubs(root)):
        if stub.parts[-3] < cutoff:
            point_stub_at_neutral(stub, origin, neutral_url)
            rewritten += 1
    removed = 0
    for png in list(Path(root).glob("og-*.png")):
        match = PNG_RE.match(png.name)
        if match and match.group(1) < cutoff:
            png.unlink()
            removed += 1
    unreferenced = delete_unreferenced_pngs(root)
    print(f"prune: cutoff {cutoff}, rewrote {rewritten} stubs, deleted {removed} dated pngs")
    return {"cutoff": cutoff, "rewritten": rewritten, "removed": removed, "unreferenced": unreferenced}


def prune_message(stats):
    return (
        f"prune share cards older than 3 years\n\n"
        f"Drop PNGs dated before {stats['cutoff']}. "
        f"Rewrote {stats['rewritten']} stubs to the neutral card and deleted {stats['removed']} images.\n"
        f"One commit, so those images are not in this branch's history.\n"
    )


# Local config the prune repository does not inherit. actions/checkout
# stores the workflow token as http.<url>.extraheader on the job checkout.
# url.*.insteadOf is what the self-test uses to aim an https origin at a
# local bare repo; a worktree push already sees both.
_ORIGIN_AUTH_PATTERNS = (
    r"^http\..*\.extraheader$",
    r"^url\..*\.insteadof$",
)


def _local_config(repo, pattern):
    proc = subprocess.run(
        ["git", "-C", str(repo), "config", "--local", "--get-regexp", pattern],
        capture_output=True,
        text=True,
        env=_git_env(),
    )
    if proc.returncode == 1 and not (proc.stdout or "").strip():
        return []
    if proc.returncode != 0:
        sys.exit(
            f"command failed ({proc.returncode}): git config --local --get-regexp\n"
            f"{_redact(proc.stderr)}"
        )
    rows = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition(" ")
        if not sep or not key or value == "":
            sys.exit("unexpected git config line while reading origin auth")
        rows.append((key, value))
    return rows


def _origin_url(repo):
    """The configured origin URL, without an insteadOf rewrite.

    `git remote get-url` applies url.*.insteadOf. The prune repository
    has to receive the URL as configured, and the rewrite rule separately,
    or a push from it does not behave like a push from the checkout.
    """
    return run(
        ["git", "-C", str(repo), "config", "--local", "--get", "remote.origin.url"]
    ).stdout.strip()


def _copy_origin_auth(src, dest):
    """Copy the checkout's local http auth onto a repository made with git init.

    Deploy and backfill push from a worktree of the job checkout, so they
    send the token actions/checkout stored as http.<url>.extraheader.
    The prune commit is built in a new repository. The origin URL does
    not include that header, and without this copy the push asks for a
    username. The header value is never printed.
    """
    for pattern in _ORIGIN_AUTH_PATTERNS:
        rows = _local_config(src, pattern)
        for key, value in rows:
            run(["git", "-C", str(dest), "config", "--local", "--add", "--", key, value])
        copied = _local_config(dest, pattern)
        if [key for key, _ in copied] != [key for key, _ in rows]:
            sys.exit("origin auth was not copied onto the prune repository")
        if [value for _, value in copied] != [value for _, value in rows]:
            sys.exit("origin auth was not copied onto the prune repository (values differ)")


def publish_orphan(repo, tree, message, *, push):
    """One parentless commit containing `tree`, force-pushed only to cards."""
    staging = Path(tempfile.mkdtemp(prefix="cards-orphan-"))
    try:
        run(["git", "init", "-q", "-b", CARDS_BRANCH, str(staging)])
        for path in Path(tree).rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(tree).as_posix()
            if not ALLOWED.match(rel):
                continue
            dest = staging / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
        run(["git", "-C", str(staging), "add", "-A"])
        if not run(["git", "-C", str(staging), "status", "--porcelain"]).stdout.strip():
            sys.exit("refusing to rewrite the cards branch with an empty tree")
        run(["git", "-C", str(staging), *git_identity(), "commit", "-m", message])
        sha = run(["git", "-C", str(staging), "rev-parse", "HEAD"]).stdout.strip()
        parent = subprocess.run(
            ["git", "-C", str(staging), "rev-parse", "--verify", "HEAD^"],
            capture_output=True,
            text=True,
        )
        if parent.returncode == 0:
            sys.exit("prune commit has a parent; old blobs would stay reachable")
        if push:
            remote = _origin_url(repo)
            run(["git", "-C", str(staging), "remote", "add", "origin", remote])
            # The URL has no token. The header lives on `repo` only.
            _copy_origin_auth(repo, staging)
            push_cards(staging, sha, force=True)
        else:
            print(f"not force-pushing {sha}; pass --push to rewrite {CARDS_REF}")
        return sha
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _html_src(repo):
    path = Path(repo) / "index.html"
    if not path.is_file():
        sys.exit(f"missing {path}")
    return path


def publish(repo, data_path, site, origin, *, push, seed_days):
    repo = Path(repo)
    data_path = Path(data_path)
    if not data_path.is_file():
        sys.exit(f"missing {data_path}")
    data = json.loads(data_path.read_text(encoding="utf-8"))
    days = rc.recent_trading_days(data, seed_days)
    if seed_days and not days:
        sys.exit("data.json has no trading days to freeze")
    print(
        f"seed window: {days[0] if days else '—'} → {days[-1] if days else '—'} "
        f"({len(days)} trading days, {seed_days} calendar days)"
    )
    with cards_worktree(repo) as wt:
        rc.reset_compress_stats()
        made = render_missing(data, wt.path, origin, days)
        frozen_report = rc.compress_report()
        print(frozen_report)
        assert_tree_shape(wt.path)
        sha = None
        if made and push:
            sha = commit_worktree(wt.path, freeze_message(made))
            if not sha:
                sys.exit("rendered cards but the worktree had nothing to commit")
            push_cards(wt.path, sha, force=False)
        elif made:
            print(f"rendered {len(made)} cards into the site only; pass --push to commit them on {CARDS_BRANCH}")
        else:
            print("no new cards; existing snapshots were left as they were")
        assemble_site(data_path, site, wt.path, _html_src(repo), origin)
        cards_stats = dir_stats(wt.path)
        site_stats = dir_stats(site)
    enforce_limit(cards_stats["bytes"], "cards branch")
    enforce_limit(site_stats["bytes"], "pages artifact")
    write_summary("Frozen share cards", [
        ("New cards", str(len(made))),
        ("Compression", frozen_report),
        ("Cards branch", _fmt_stats(cards_stats)),
        ("PNGs on the branch", f"{cards_stats['pngs']} ({cards_stats['png_bytes'] / 1e6:.2f} MB)"),
        ("Stubs on the branch", f"{cards_stats['stubs']} ({cards_stats['stub_bytes'] / 1e6:.2f} MB)"),
        ("Pages artifact", _fmt_stats(site_stats)),
        ("Limit", "900 MB"),
    ])
    return {"new": made, "sha": sha, "cards": cards_stats, "site": site_stats, "report": frozen_report}


def prune(repo, origin, *, push, today=None):
    if today is None:
        today = datetime.datetime.now(datetime.timezone.utc).date()
    elif isinstance(today, str):
        today = datetime.date.fromisoformat(today)
    with cards_worktree(repo) as wt:
        if not wt.existed:
            print("no cards branch; nothing to prune")
            write_summary("Prune frozen share cards", [
                ("Cards branch", "absent"),
                ("Limit", "900 MB"),
            ])
            return None
        stats = prune_tree(wt.path, today, origin)
        assert_tree_shape(wt.path)
        cards_stats = dir_stats(wt.path)
        publish_orphan(repo, wt.path, prune_message(stats), push=push)
    enforce_limit(cards_stats["bytes"], "cards branch")
    write_summary("Prune frozen share cards", [
        ("Cutoff", stats["cutoff"]),
        ("Stubs pointed at the neutral card", str(stats["rewritten"])),
        ("PNGs deleted", str(stats["removed"])),
        ("Cards branch after rewrite", _fmt_stats(cards_stats)),
        ("PNGs remaining", str(cards_stats["pngs"])),
        ("Stubs remaining", str(cards_stats["stubs"])),
        ("Limit", "900 MB"),
    ])
    return {"prune": stats, "cards": cards_stats}


def measure(repo, data_path, site, origin):
    """Assemble the artifact the way deploy does, without committing."""
    with cards_worktree(repo) as wt:
        if not wt.existed:
            print("no cards branch; the artifact would only carry the live shell and neutral stubs")
        assemble_site(data_path, site, wt.path, _html_src(repo), origin)
        cards_stats = dir_stats(wt.path) if wt.existed else {
            "bytes": 0, "files": 0, "pngs": 0, "png_bytes": 0, "stubs": 0, "stub_bytes": 0,
        }
        site_stats = dir_stats(site)
    enforce_limit(cards_stats["bytes"], "cards branch")
    enforce_limit(site_stats["bytes"], "pages artifact")
    write_summary("Pages artifact after prune", [
        ("Cards branch", _fmt_stats(cards_stats)),
        ("Pages artifact", _fmt_stats(site_stats)),
        ("PNGs in the artifact", str(site_stats["pngs"])),
        ("Stubs in the artifact", str(site_stats["stubs"])),
        ("Limit", "900 MB"),
    ])
    return {"cards": cards_stats, "site": site_stats}


def _expect(condition, message):
    if not condition:
        sys.exit(message)


# Self-test only. The base64 blob is "cards-prune-push". Not a credential.
# The self-test fails if that blob shows up in the log.
_TEST_ORIGIN = "https://127.0.0.1:9/cards-self-test/tickerscope.git"
_TEST_AUTH_HEADER = "AUTHORIZATION: basic Y2FyZHMtcHJ1bmUtcHVzaA=="


def _checked_call(fn):
    """Run fn, then fail if the fake auth header was written to the log."""
    out = io.StringIO()
    err = io.StringIO()
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = out, err
    try:
        return fn()
    finally:
        sys.stdout, sys.stderr = old_out, old_err
        text = out.getvalue() + err.getvalue()
        marker = _TEST_AUTH_HEADER.split()[-1]
        if marker in text:
            sys.exit("self-test printed the auth header")
        sys.stdout.write(out.getvalue())
        sys.stderr.write(err.getvalue())


def _auth_marker_absent(text):
    _expect(_TEST_AUTH_HEADER.split()[-1] not in text, "self-test printed the auth header")


def _origin_auth_roundtrip():
    """A fresh repo can push only after it receives the checkout's local auth.

    The origin URL matches actions/checkout: https, no userinfo. The token
    is an http.extraheader. url.insteadOf sends that https URL to a local
    bare repo so the push never leaves the machine. maintenance.auto stays
    off there, same as the prune simulation.
    """
    root = Path(tempfile.mkdtemp(prefix="cards-auth-"))
    try:
        bare = root / "origin.git"
        src = root / "src"
        dest = root / "dest"
        run(["git", "init", "--bare", "-q", "-b", "main", str(bare)])
        run(["git", "-C", str(bare), "config", "maintenance.auto", "false"])
        run(["git", "-C", str(bare), "config", "gc.auto", "0"])
        run(["git", "init", "-q", "-b", "main", str(src)])
        run(["git", "-C", str(src), "remote", "add", "origin", _TEST_ORIGIN])
        run(["git", "-C", str(src), "config", "--local", f"url.{bare.resolve()}.insteadOf", _TEST_ORIGIN])
        run([
            "git", "-C", str(src), "config", "--local",
            "http.https://github.com/.extraheader", _TEST_AUTH_HEADER,
        ])

        plain = root / "plain"
        empty = root / "empty"
        run(["git", "init", "-q", "-b", "main", str(plain)])
        run(["git", "init", "-q", "-b", "main", str(empty)])
        _copy_origin_auth(plain, empty)
        _expect(
            _local_config(empty, _ORIGIN_AUTH_PATTERNS[0]) == [],
            "copied an extraheader that was not configured",
        )

        run(["git", "init", "-q", "-b", CARDS_BRANCH, str(dest)])
        remote = _origin_url(src)
        _expect(remote == _TEST_ORIGIN, "origin URL drifted")
        _expect("@" not in remote, "origin URL contains credentials")
        run(["git", "-C", str(dest), "remote", "add", "origin", remote])
        _copy_origin_auth(src, dest)
        got = run([
            "git", "-C", str(dest), "config", "--local", "--get",
            "http.https://github.com/.extraheader",
        ]).stdout.strip()
        _expect(got == _TEST_AUTH_HEADER, "extraheader was not copied to the prune repository")
        rewritten = run(["git", "-C", str(dest), "remote", "get-url", "origin"]).stdout.strip()
        _expect(rewritten == str(bare.resolve()), "copied insteadOf did not rewrite origin")
        (dest / "README.md").write_text("auth\n", encoding="utf-8")
        run(["git", "-C", str(dest), "add", "README.md"])
        run(["git", "-C", str(dest), *git_identity(), "commit", "-m", "auth push"])
        sha = run(["git", "-C", str(dest), "rev-parse", "HEAD"]).stdout.strip()
        push_cards(dest, sha, force=True)
        _expect(_rev(bare, CARDS_REF) == sha, "temp clone push did not update cards")

        naked = root / "naked"
        run(["git", "init", "-q", "-b", CARDS_BRANCH, str(naked)])
        run(["git", "-C", str(naked), "remote", "add", "origin", remote])
        run(["git", "-C", str(naked), "config", "--local", "http.connectTimeout", "3"])
        (naked / "README.md").write_text("naked\n", encoding="utf-8")
        run(["git", "-C", str(naked), "add", "README.md"])
        run(["git", "-C", str(naked), *git_identity(), "commit", "-m", "naked push"])
        naked_sha = run(["git", "-C", str(naked), "rev-parse", "HEAD"]).stdout.strip()
        failed = False
        try:
            # Not push_cards: that prints the refspec before it knows the
            # push was refused, which reads as a successful push in the log.
            run(["git", "-C", str(naked), "push", "--force", "origin", cards_refspec(naked_sha)])
        except SystemExit as exc:
            failed = True
            message = exc.code if isinstance(exc.code, str) else str(exc)
            _auth_marker_absent(message)
        _expect(failed, "a temp repository pushed without the copied auth config")
        print("temp clone without copied auth was refused")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _unit_tests():
    _expect(retention_cutoff(datetime.date(2026, 12, 7)) == datetime.date(2023, 12, 7), "cutoff drifted")
    _expect(retention_cutoff(datetime.date(2024, 2, 29)) == datetime.date(2021, 2, 28), "leap day cutoff")
    sha = "a" * 40
    _expect(cards_refspec(sha) == f"{sha}:{CARDS_REF}", "refspec drifted")
    try:
        cards_refspec("refs/heads/main")
    except SystemExit:
        pass
    else:
        sys.exit("a branch name was accepted as a push target")
    try:
        enforce_limit(LIMIT_BYTES + 1, "cards branch")
    except SystemExit as exc:
        _expect("over the 900 MB limit" in str(exc), f"limit message {exc}")
    else:
        sys.exit("the 900 MB limit did not fail the run")
    _expect(ALLOWED.match("og-2026-12-04-1M-combined-0123456789.png"), "dated png rejected")
    _expect(ALLOWED.match("og-2026-12-04-10Y-individual-abcdef0123.png"), "10Y png rejected")
    _expect(ALLOWED.match("s/2026-12-04/6M-combined/index.html"), "dated stub rejected")
    _expect(not ALLOWED.match("index.html"), "index.html would be committed to cards")
    _expect(not ALLOWED.match("data.json"), "data.json would be committed to cards")
    _expect(not ALLOWED.match("og-neutral.png"), "the neutral card is regenerated, not frozen")
    _expect(not ALLOWED.match("s/1M-combined/index.html"), "an undated stub would be frozen")
    _expect(not ALLOWED.match("s/2026-12-04/1M-combined/extra.html"), "extra stub file")
    redacted = _redact(
        "fatal: AUTHORIZATION: basic Y2FyZHMtcHJ1bmUtcHVzaA==\n"
        "https://x-access-token:not-a-token@github.com/andrey-stepantsov/tickerscope\n"
    )
    _auth_marker_absent(redacted)
    _expect("not-a-token" not in redacted, "url userinfo leaked through redact")
    _expect("AUTHORIZATION: basic ***" in redacted, "redact dropped the header marker")
    _expect(
        "https://github.com/andrey-stepantsov/tickerscope" in redacted,
        "redact dropped the host",
    )
    _origin_auth_roundtrip()
    page = (Path(__file__).resolve().parent / "index.html").read_text(encoding="utf-8")
    stamped = stamp_archive_start(page, "2026-11-09")
    _expect('const CARD_ARCHIVE_START="2026-11-09";' in stamped, "archive start was not stamped")
    _expect(stamp_archive_start(stamped, "") == page or 'const CARD_ARCHIVE_START="";' in stamp_archive_start(stamped, ""), "empty stamp")
    print("unit checks ok")


def _commit(repo, message):
    run(["git", "-C", str(repo), *git_identity(), "commit", "-m", message])


def _rev(repo, ref):
    return run(["git", "-C", str(repo), "rev-parse", ref]).stdout.strip()


def _scale_pack(pack, factor):
    for key in ("series", "benches"):
        block = pack.get(key) or {}
        for values in block.values():
            if not isinstance(values, list):
                continue
            for i, value in enumerate(values):
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    values[i] = round(value * factor, 4)


def _extend_fixture(data, day):
    """Append one daily session and scale every close, so a re-render would differ."""
    data = json.loads(json.dumps(data))
    _scale_pack(data["daily"], 1.08)
    _scale_pack(data["weekly"], 1.08)
    daily = data["daily"]
    daily["dates"].append(day)
    for key in ("series", "benches"):
        for values in daily[key].values():
            last = None
            for value in reversed(values):
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    last = value
                    break
            values.append(last)
    return data


def _png_bytes_by_day(root, day):
    files = sorted(Path(root).glob(f"og-{day}-*.png"))
    return {path.name: path.read_bytes() for path in files}


def simulate():
    """Three publishes and a prune, against a local bare remote. Nothing leaves the machine.

    The runner's origin is an https URL with no credentials in it, the same
    shape actions/checkout writes. A local url.insteadOf rewrites that URL
    to the bare repo, and a fake http.extraheader stands in for the workflow
    token. Both are local config on the runner. The prune push is made from
    a new repository, so it reaches the bare repo only when those keys are
    copied across. maintenance.auto stays off on the bare repo.
    """
    root = Path(tempfile.mkdtemp(prefix="cards-sim-"))
    print(f"simulate: {root}")
    try:
        bare = root / "origin.git"
        runner = root / "runner"
        run(["git", "init", "--bare", "-q", "-b", "main", str(bare)])
        # Git 2.56 receive-pack ends every push with
        # `git maintenance run --auto --detach`. Unscheduled maintenance
        # defaults to a geometric repack: unreachable objects younger than
        # two weeks go into a cruft pack, and core.multiPackIndex writes a
        # multi-pack index. That repack does not take the gc.pid lock, and
        # --detach returns before it finishes, so it can write the cruft
        # pack after the `gc --prune=now` below and put this blob back.
        # The blob is already unreachable by then; this only stops the
        # background repack from racing the assertion.
        run(["git", "-C", str(bare), "config", "maintenance.auto", "false"])
        run(["git", "-C", str(bare), "config", "gc.auto", "0"])
        run(["git", "init", "-q", "-b", "main", str(runner)])
        run(["git", "-C", str(runner), "remote", "add", "origin", _TEST_ORIGIN])
        run(["git", "-C", str(runner), "config", "--local", f"url.{bare.resolve()}.insteadOf", _TEST_ORIGIN])
        run([
            "git", "-C", str(runner), "config", "--local",
            "http.https://github.com/.extraheader", _TEST_AUTH_HEADER,
        ])
        shutil.copy(Path(__file__).resolve().parent / "index.html", runner / "index.html")
        (runner / "README.md").write_text("main\n", encoding="utf-8")
        run(["git", "-C", str(runner), "add", "index.html", "README.md"])
        _commit(runner, "initial")
        run(["git", "-C", str(runner), "push", "-u", "origin", "main"])
        main_sha = _rev(bare, "refs/heads/main")

        data = rc._fixture()
        data_path = runner / "data.json"
        data_path.write_text(json.dumps(data), encoding="utf-8")
        site = runner / "_site"
        seed_days = 4

        first = publish(runner, data_path, site, rc.SITE, push=True, seed_days=seed_days)
        _expect(first["sha"], "the first run did not commit the seed")
        _expect(_rev(bare, "refs/heads/main") == main_sha, "seeding moved main")
        cards_sha = _rev(bare, CARDS_REF)
        days = rc.recent_trading_days(data, seed_days)
        _expect(len(first["new"]) == len(days) * len(rc.RANGES) * len(rc.AGGS), "seed did not freeze every slot")
        oldest = days[0]
        snap = root / "snap"
        run(["git", "clone", "-q", "-b", CARDS_BRANCH, str(bare), str(snap)])
        frozen = _png_bytes_by_day(snap, oldest)
        _expect(frozen, f"no png for {oldest}")
        oldest_stub = (snap / "s" / oldest / "1M-combined" / "index.html").read_text(encoding="utf-8")
        _expect("og-neutral.png" not in oldest_stub, "a seeded stub points at the neutral card")
        _expect(f"/s/{oldest}/1M-combined/" in oldest_stub, "seeded og:url")

        # Second run: prices move and a new session opens. Old bytes must not.
        nxt = "2026-12-04"
        data_path.write_text(json.dumps(_extend_fixture(data, nxt)), encoding="utf-8")
        second = publish(runner, data_path, site, rc.SITE, push=True, seed_days=seed_days)
        _expect(second["sha"] and second["sha"] != cards_sha, "the new session was not a new commit")
        _expect({row["day"] for row in second["new"]} == {nxt}, f"re-rendered an existing day: {second['new']}")
        _expect(_rev(bare, "refs/heads/main") == main_sha, "the second publish moved main")
        run(["git", "-C", str(snap), "fetch", "-q", "origin"])
        run(["git", "-C", str(snap), "reset", "--hard", "-q", f"origin/{CARDS_BRANCH}"])
        for name, blob in frozen.items():
            got = (snap / name).read_bytes()
            _expect(got == blob, f"{name} changed after a later publish")
        _expect((snap / "s" / nxt / "10Y-individual" / "index.html").is_file(), "new day has no stub")

        # Third run: nothing new, so the branch does not move.
        held = _rev(bare, CARDS_REF)
        third = publish(runner, data_path, site, rc.SITE, push=True, seed_days=seed_days)
        _expect(third["new"] == [], "a quiet run rendered cards")
        _expect(third["sha"] is None, "a quiet run committed")
        _expect(_rev(bare, CARDS_REF) == held, "a quiet run moved the cards branch")

        # An old card that cleanup must drop, plus its stub, which must stay.
        old_png = "og-2020-01-02-1M-combined-0123456789.png"
        # Unique bytes, so the blob is not shared with a card we keep.
        (snap / old_png).write_bytes(b"pruned-share-card\n" + b"\x00unique-2020-card")
        old_blob = run(["git", "-C", str(snap), "hash-object", "-w", old_png]).stdout.strip()
        old_stub = snap / "s" / "2020-01-02" / "1M-combined" / "index.html"
        old_stub.parent.mkdir(parents=True, exist_ok=True)
        model = rc.build_view(data, "1M", "combined")
        old_stub.write_text(
            rc.stub_html(model, f"{rc.SITE}/{old_png}", rc.SITE, asof="2020-01-02"),
            encoding="utf-8",
        )
        run(["git", "-C", str(snap), "add", "-A"])
        _commit(snap, "inject a card from 2020")
        run(["git", "-C", str(snap), "push", "origin", f"HEAD:{CARDS_REF}"])
        parents_before = run(["git", "-C", str(bare), "rev-list", "--count", CARDS_BRANCH]).stdout.strip()
        _expect(int(parents_before) >= 3, "expected the seed, the new day, and the injected card")

        # Origin is still the https URL. The token is only in the runner's
        # local http.extraheader, and url.insteadOf points that URL at the
        # bare repo. prune force-pushes from a new repository, so this
        # reaches `bare` only if that config is copied.
        origin_url = _origin_url(runner)
        _expect(origin_url == _TEST_ORIGIN, "prune self-test origin lost the https URL")
        _expect("@" not in origin_url, "prune self-test origin contains credentials")
        pruned = prune(runner, rc.SITE, push=True, today=datetime.date(2026, 12, 7))
        _expect(pruned["prune"]["cutoff"] == "2023-12-07", pruned["prune"])
        _expect(pruned["prune"]["removed"] >= 1, "the 2020 png was not deleted")
        _expect(_rev(bare, "refs/heads/main") == main_sha, "prune moved main")
        parent = subprocess.run(
            ["git", "-C", str(bare), "rev-parse", "--verify", f"{CARDS_BRANCH}^"],
            capture_output=True,
            text=True,
        )
        _expect(parent.returncode != 0, "the rewritten cards commit still has a parent")
        _expect(run(["git", "-C", str(bare), "rev-list", "--count", CARDS_BRANCH]).stdout.strip() == "1", "cards history was not squashed")
        refs = run(["git", "-C", str(bare), "show-ref"]).stdout
        ref_names = {line.split()[1] for line in refs.splitlines() if line.strip()}
        _expect(ref_names == {"refs/heads/main", CARDS_REF}, f"unexpected refs after prune: {ref_names}")
        reachable = run(["git", "-C", str(bare), "rev-list", "--objects", "--all"]).stdout
        _expect(old_png not in reachable, "the pruned png path is still reachable from a branch")
        _expect(old_blob not in reachable, "the pruned png blob is still reachable from a branch")
        _expect("s/2020-01-02/1M-combined/index.html" in reachable, "the stub was deleted with its card")
        _expect(any(name in reachable for name in frozen), "a kept png disappeared from the rewritten branch")
        # `rev-list --all` ignores reflogs. Drop them before gc so this
        # checks that the blob is actually removable, not just absent from
        # a branch tip. Bare repos do not write reflogs unless
        # core.logAllRefUpdates is set; expiring them keeps the check
        # honest if that changes.
        run([
            "git", "-C", str(bare), "reflog", "expire",
            "--expire=now", "--expire-unreachable=now", "--all",
        ])
        run(["git", "-C", str(bare), "gc", "--prune=now", "--quiet"])
        gone = subprocess.run(
            ["git", "-C", str(bare), "cat-file", "-e", old_blob],
            capture_output=True,
            text=True,
        )
        _expect(gone.returncode != 0, "pruned blob was still in the bare repo after gc")

        run(["git", "-C", str(snap), "fetch", "-q", "origin"])
        run(["git", "-C", str(snap), "reset", "--hard", "-q", f"origin/{CARDS_BRANCH}"])
        _expect(not (snap / old_png).exists(), "pruned png is still in the tree")
        rewritten = (snap / "s" / "2020-01-02" / "1M-combined" / "index.html").read_text(encoding="utf-8")
        _expect(f"{rc.SITE}/{NEUTRAL_PNG}" in rewritten, "pruned stub does not point at the neutral card")
        _expect("%" not in rewritten.split("<title>", 1)[1].split("</title>", 1)[0], "pruned stub kept a figure in the title")
        _expect(f'og:url" content="{rc.SITE}/s/2020-01-02/1M-combined/"' in rewritten, "pruned stub lost its url")
        for name, blob in frozen.items():
            _expect((snap / name).read_bytes() == blob, f"prune changed {name}")

        measured = measure(runner, data_path, site, rc.SITE)
        _expect(measured["site"]["bytes"] > measured["cards"]["bytes"], "the artifact should be the branch plus the live shell")
        weekly_dates = data["weekly"]["dates"]
        outside = weekly_dates[0]
        _expect(outside < days[0], "fixture has no trading day outside the seed window")
        _expect(not (snap / "s" / outside / "3M-individual" / "index.html").exists(), "a never-rendered day was committed")
        neutral_stub = site / "s" / outside / "3M-individual" / "index.html"
        _expect(neutral_stub.is_file(), f"missing 200 stub for {outside}")
        neutral_text = neutral_stub.read_text(encoding="utf-8")
        _expect(f"{rc.SITE}/{NEUTRAL_PNG}" in neutral_text, "fallback stub image")
        _expect(f'og:url" content="{rc.SITE}/s/{outside}/3M-individual/"' in neutral_text, "fallback og:url")
        _expect('name="twitter:card" content="summary_large_image"' in neutral_text, "fallback twitter card")
        _expect("location.replace(target);" in neutral_text, "fallback stub does not redirect")
        kept = site / "s" / oldest / "1M-combined" / "index.html"
        _expect(kept.read_bytes() == oldest_stub.encode("utf-8"), "assemble rewrote a frozen stub")
        fallback = (site / "404.html").read_text(encoding="utf-8")
        _expect('http-equiv="refresh"' not in fallback, "404 grew a meta refresh")
        root_html = (site / "index.html").read_text(encoding="utf-8")
        _expect(f'const CARD_ARCHIVE_START="{oldest}";' in root_html, "published page did not learn the archive start")
        _expect((site / NEUTRAL_PNG).is_file(), "stable neutral png missing from the artifact")
        _expect(not (site / "s" / "2010-01-04" / "1M-combined" / "index.html").exists(), "a date outside retention and the archive got a stub")

        # Growth from the cards this simulation actually compressed.
        made = first["new"] + second["new"]
        raw = sum(row["raw"] for row in made)
        small = sum(row["small"] for row in made)
        per = small / len(made)
        ratio = small / raw
        # PR #12 measured 29.28 MB across 151 published PNGs (about 190 KB).
        live_raw = 29.28e6 / 151
        live = live_raw * ratio
        sessions = 252
        year = sessions * 12 * live
        stubs_year = sessions * 12 * (first["cards"]["stub_bytes"] / first["cards"]["stubs"])
        print(
            f"measured fixture card: {raw / len(made) / 1000:.1f} KB → {per / 1000:.1f} KB "
            f"({ratio:.0%}, {made[0]['method']})"
        )
        print(
            f"scaled from the merged 30-day build ({live_raw / 1000:.0f} KB truecolor): "
            f"about {live / 1000:.0f} KB compressed"
        )
        print(
            f"estimate: {sessions} sessions × 12 cards ≈ {year / 1e6:.0f} MB of PNGs per year, "
            f"{year * 3 / 1e6:.0f} MB over 3 years, plus {stubs_year * 3 / 1e6:.1f} MB of stubs"
        )
        print("simulate ok")
        return {
            "fixture_raw": raw / len(made),
            "fixture_small": per,
            "ratio": ratio,
            "method": made[0]["method"],
            "live_raw": live_raw,
            "live_small": live,
            "year_png": year,
            "three_year_png": year * 3,
            "three_year_stubs": stubs_year * 3,
        }
    finally:
        shutil.rmtree(root, ignore_errors=True)


def self_test():
    _checked_call(_unit_tests)
    _checked_call(simulate)
    print("self-test ok")


def _parse_today(value):
    if not value:
        return None
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        sys.exit(f"--today must be YYYY-MM-DD, got {value!r}")


def main():
    parser = argparse.ArgumentParser(description="Freeze dated share cards on the cards branch.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    pub = sub.add_parser("publish", help="Render missing cards, commit them, and assemble _site.")
    pub.add_argument("--data", default="data.json")
    pub.add_argument("--site", default="_site")
    pub.add_argument("--repo", default=".")
    pub.add_argument("--origin", default=rc.SITE)
    pub.add_argument("--push", action="store_true", help="Push the new commit to refs/heads/cards. Not a force-push.")
    pub.add_argument("--seed-days", type=int, default=rc.HISTORY_DAYS,
                     help="Calendar days of trading sessions to fill in when the stub is missing. Default 30.")

    prn = sub.add_parser("prune", help="Delete cards older than 3 years and force-push one new commit.")
    prn.add_argument("--repo", default=".")
    prn.add_argument("--origin", default=rc.SITE)
    prn.add_argument("--push", action="store_true", help="Force-push refs/heads/cards only.")
    prn.add_argument("--today", default=None, help="YYYY-MM-DD. Defaults to today's UTC date.")

    meas = sub.add_parser("measure", help="Assemble _site from the current cards branch and check the 900 MB cap.")
    meas.add_argument("--data", default="data.json")
    meas.add_argument("--site", default="_site")
    meas.add_argument("--repo", default=".")
    meas.add_argument("--origin", default=rc.SITE)

    sub.add_parser("simulate", help="Run several days of publishes and a prune against a temporary git remote.")
    sub.add_parser("self-test", help="Unit checks plus the temporary-remote simulation.")

    args = parser.parse_args()
    if args.cmd == "self-test":
        self_test()
    elif args.cmd == "simulate":
        simulate()
    elif args.cmd == "publish":
        publish(args.repo, args.data, args.site, args.origin, push=args.push, seed_days=args.seed_days)
    elif args.cmd == "prune":
        prune(args.repo, args.origin, push=args.push, today=_parse_today(args.today))
    elif args.cmd == "measure":
        measure(args.repo, args.data, args.site, args.origin)
    else:
        sys.exit(f"unknown command {args.cmd}")


if __name__ == "__main__":
    main()

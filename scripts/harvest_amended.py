"""Harvest CRZ's own index of amended contracts, month by month.

    python scripts/harvest_amended.py                    # walk everything missing
    python scripts/harvest_amended.py --from 2024-01 --to 2024-12
    python scripts/harvest_amended.py --browser          # fetch through a real browser
    python scripts/harvest_amended.py --status

Why this exists: `amount_total` is a lower bound on any amended contract, and
nothing in our data says which contracts those are. This index turns that
unknown-unknown into a known-unknown — the twin can then report a contract as
amended with a value, amended with the value not published, or not amended,
instead of silently understating it (postmortem F-1).

Validated before building: the listing's marker caught 124 of 124 amended
contracts with 0 misses (95% CI on sensitivity 97.0–100%).

Two things degrade the listing and both are handled by walking a DATE WINDOW that
splits when it is too big (D-058):
  * offset — `?page=250` responds, `?page=3000` times out past 45 s; and
  * volume — heavy COVID months exceed any flat page cap.
A window that reaches `PAGE_SOFT_CAP` without ending, or that keeps timing out, is
bisected by date and each half is walked from page 0, so no query ever pages deep.
A window is COMPLETE only when a page comes back SHORT. A single day that still
can't complete is marked BLOCKED and the walk CONTINUES to the next month rather
than aborting the whole run.

As of 2026-07-27 the listing endpoint sits behind a bot guard that stalls plain
`urllib` (D-059); pass `--browser` to fetch through a real browser that clears it.

Resume is per month: a month is skipped once `complete`, and an interrupted month
is re-walked from scratch — the index insert is idempotent (INSERT OR REPLACE), so
re-reading a window costs time, never correctness. Writes to the staging DB, so the
main DB's single writer is never held.
"""
from __future__ import annotations

import argparse
import calendar
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from connectors import crz_dodatky as cd            # noqa: E402

STAGE = "data/dodatky_scrape.duckdb"
SCHEMA = Path(__file__).resolve().parents[1] / "schema" / "dodatok_page_v0.sql"
ROWS_PER_PAGE = 20
PAGE_SOFT_CAP = 200         # page deeper than this in ONE window → split by date instead.
                            # 200 (=4,000 rows) not 100: the endpoint serves page ~250 fine
                            # (only ~page 3000 times out), and 2020+ months average ~3,400
                            # amended/mo — a 100-cap bisected almost all of them 3-4 levels
                            # deep, each level re-walking from page 0. 200 lets a typical
                            # busy month finish in ONE flat walk, roughly halving the grind.
RETRIES = 3                 # per-page retries on timeout before the window is split
FIRST = (2011, 1)           # CRZ starts 2011-01-01


def months(a: tuple[int, int], b: tuple[int, int]):
    y, m = a
    while (y, m) <= b:
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def _range_url(od: date, do: date, page: int) -> str:
    """CRZ listing URL for an arbitrary [od, do] date window, `page` 0-based."""
    return cd.AMENDED_URL.format(od=f"{od.day}.{od.month}.{od.year}",
                                 do=f"{do.day}.{do.month}.{do.year}", page=int(page))


def _make_reader(fetch):
    """Wrap a raw HTML fetcher into read(od, do, page) -> parsed rows."""
    def read(od: date, do: date, page: int):
        return cd.parse_listing(fetch(_range_url(od, do, page)))
    return read


def _read_with_retries(read, od, do, page, pace, retries):
    """Return parsed rows, or None if the page keeps failing (→ split the window)."""
    for attempt in range(retries):
        try:
            return read(od, do, page)
        except Exception as e:               # noqa: BLE001 — timeout/network, want the name
            if attempt + 1 >= retries:
                print(f"  ! {od}..{do} page {page}: {type(e).__name__}")
                return None
            if pace:
                time.sleep(pace * 4)
    return None


class _Checkpoint:
    """Window-level resume (D-061). Remembers which [od, do] windows already
    resolved, so an interrupted heavy month resumes instead of re-walking from
    page 0. Backed by `crz_amended_window` in the staging DB. Injected into
    walk_window, so the walk stays unit-testable with an in-memory stand-in."""

    def __init__(self, conn):
        self.conn = conn

    def status(self, od: date, do: date):
        r = self.conn.execute(
            "SELECT status FROM crz_amended_window WHERE date_from = ? AND date_to = ?",
            [od, do]).fetchone()
        return r[0] if r else None

    def mark(self, od: date, do: date, status: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO crz_amended_window "
            "(date_from, date_to, status, updated_at) VALUES (?, ?, ?, now())",
            [od, do, status])


def walk_window(read, insert, od: date, do: date, pace: float,
                page_soft_cap: int = PAGE_SOFT_CAP, retries: int = RETRIES,
                checkpoint=None):
    """Walk [od, do] shallowly; split by date when too big. Pure logic — `read`,
    `insert` and `checkpoint` are injected, so this is unit-tested without net or DB.

    Returns (found, blocked) where `blocked` lists single-day windows that could
    not be completed. `found` is a walk counter (may double-count across a split);
    the authoritative per-month count comes from the index, not from here.

    With a `checkpoint` (D-061), a window resolved on a prior run is not re-walked:
    'done' returns immediately, 'split' descends straight to its children without
    re-paging. This is what makes a heavy month resume where it stopped instead of
    restarting from page 0.
    """
    state = checkpoint.status(od, do) if checkpoint is not None else None
    if state == "done":
        return 0, []

    found = 0
    if state != "split":                            # walk this window's own pages
        page, short = 0, False
        print(f"    {od}..{do} …", flush=True)      # heartbeat so a long wait isn't silent
        while page < page_soft_cap:
            t0 = time.monotonic()
            rows = _read_with_retries(read, od, do, page, pace, retries)
            dt = time.monotonic() - t0
            if rows is None:
                break                               # too flaky here → split
            insert(rows)
            found += len(rows)
            if dt > 3:                              # surface the slow (cold / challenge) fetches
                print(f"      p{page}: {len(rows)} rows in {dt:.0f}s", flush=True)
            page += 1
            if len(rows) < ROWS_PER_PAGE:           # the only signal the window ended
                short = True
                break
            if pace:
                time.sleep(pace)

        if short:
            if checkpoint is not None:
                checkpoint.mark(od, do, "done")
            return found, []
        if od >= do:                                # can't split a single day further
            print(f"  ! {od} BLOCKED — single day still failing, left for a re-run")
            return found, [(od, do)]                # NOT marked → retried next run
        if checkpoint is not None:
            checkpoint.mark(od, do, "split")

    mid = od + (do - od) // 2
    f1, b1 = walk_window(read, insert, od, mid, pace, page_soft_cap, retries, checkpoint)
    f2, b2 = walk_window(read, insert, mid + timedelta(days=1), do, pace,
                         page_soft_cap, retries, checkpoint)
    return found + f1 + f2, b1 + b2


def _is_complete(conn, period: str) -> bool:
    row = conn.execute("SELECT complete FROM crz_amended_progress WHERE period = ?",
                       [period]).fetchone()
    return bool(row and row[0])


def harvest(start, end, pace: float, fetch=cd._default_fetcher) -> None:
    conn = duckdb.connect(STAGE)
    cd.init_schema(conn, SCHEMA)
    read = _make_reader(fetch)
    checkpoint = _Checkpoint(conn)                  # D-061: window-level resume
    todo = [p for p in months(start, end) if not _is_complete(conn, f"{p[0]}-{p[1]:02d}")]
    print(f"# {len(todo)} month(s) to walk, pace {pace}s")

    for y, m in todo:
        period = f"{y}-{m:02d}"

        def insert(rows, _p=period):
            for r in rows:
                conn.execute(
                    "INSERT OR REPLACE INTO crz_amended_index "
                    "(crz_id, period, listed_at, provenance) "
                    "VALUES (?, ?, now(), 'observed')", [r["crz_id"], _p])

        od = date(y, m, 1)
        do = date(y, m, calendar.monthrange(y, m)[1])
        _, blocked = walk_window(read, insert, od, do, pace, checkpoint=checkpoint)

        n_month, = conn.execute("SELECT COUNT(*) FROM crz_amended_index WHERE period = ?",
                                [period]).fetchone()
        complete = not blocked
        conn.execute("DELETE FROM crz_amended_progress WHERE period = ?", [period])
        conn.execute("INSERT INTO crz_amended_progress (period, pages_read, n_contracts,"
                     " complete, updated_at) VALUES (?,?,?,?, now())",
                     [period, 0, n_month, complete])

        n_total, = conn.execute("SELECT COUNT(*) FROM crz_amended_index").fetchone()
        if blocked:
            print(f"  ! {period}: {len(blocked)} day-window(s) BLOCKED "
                  f"(> {page_cap_rows()} rows in a single day) — left INCOMPLETE")
        print(f"  {period}: {n_month:>5} amended in index | index total {n_total:,}")
    conn.close()
    status()


def page_cap_rows() -> int:
    return PAGE_SOFT_CAP * ROWS_PER_PAGE


def status() -> None:
    if not Path(STAGE).exists():
        print("# no staging DB")
        return
    c = duckdb.connect(STAGE, read_only=True)
    try:
        n, = c.execute("SELECT COUNT(*) FROM crz_amended_index").fetchone()
        done, part = c.execute("""SELECT COUNT(*) FILTER (WHERE complete),
            COUNT(*) FILTER (WHERE NOT complete) FROM crz_amended_progress""").fetchone()
    except duckdb.Error:
        print("# nothing harvested yet")
        return
    total_months = sum(1 for _ in months(FIRST, (date.today().year, date.today().month)))
    print(f"# amended-contract index: {n:,} contracts")
    print(f"#   months complete {done}/{total_months} | in progress {part}")
    if n:
        rng = c.execute("SELECT MIN(period), MAX(period) FROM crz_amended_index").fetchone()
        print(f"#   periods covered {rng[0]} .. {rng[1]}")
        known, = c.execute("""SELECT COUNT(*) FROM crz_amended_index i
            JOIN crz_contract_page p ON p.crz_id = i.crz_id""").fetchone()
        print(f"#   of those, already fetched in detail: {known:,}")


def _period(s: str) -> tuple[int, int]:
    y, m = s.split("-")
    return int(y), int(m)


def main() -> None:
    today = date.today()
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start", default="2011-01")
    ap.add_argument("--to", dest="end", default=f"{today.year}-{today.month:02d}")
    ap.add_argument("--pace", type=float, default=2.5)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--browser", action="store_true",
                    help="fetch through a real browser (defeats the bot guard on the listing)")
    ap.add_argument("--headful", action="store_true", help="show the browser window")
    a = ap.parse_args()
    if a.status:
        status()
        return
    if a.browser:
        from connectors.crz_browser import BrowserFetcher
        bf = BrowserFetcher(headful=a.headful)
        try:
            harvest(_period(a.start), _period(a.end), a.pace, fetch=bf.fetch)
        finally:
            bf.close()
    else:
        harvest(_period(a.start), _period(a.end), a.pace)


if __name__ == "__main__":
    main()

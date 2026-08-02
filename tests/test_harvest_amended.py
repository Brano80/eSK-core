"""D-058 checks: the date-window walk splits heavy windows and never aborts on a
blocked one. Pure logic — no network, no DB (fetch/insert are injected)."""
import calendar
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import harvest_amended as h            # noqa: E402


def _month_universe(month, per_day):
    """{day: [globally-unique ids]} for one month."""
    uni, nid = {}, month * 1_000_000
    for day, cnt in per_day.items():
        uni[day] = list(range(nid, nid + cnt))
        nid += cnt
    return uni


class _Reader:
    """Serves a month's ids for any [od, do] sub-window, 20 per page, short at end."""
    def __init__(self, uni):
        self.uni = uni
        self.max_page = -1

    def _ids(self, od, do):
        out = []
        for day, ids in sorted(self.uni.items()):
            if od.day <= day <= do.day:
                out += ids
        return sorted(out)

    def __call__(self, od, do, page):
        self.max_page = max(self.max_page, page)
        ids = self._ids(od, do)
        chunk = ids[page * h.ROWS_PER_PAGE:(page + 1) * h.ROWS_PER_PAGE]
        return [{"crz_id": i, "doplnena": True} for i in chunk]


def test_heavy_window_splits_until_short_with_full_coverage():
    # a month too big to walk flat under a soft cap of 5 pages
    per_day = {d: (25 if d % 3 else 5) for d in range(1, 32)}
    uni = _month_universe(5, per_day)
    reader = _Reader(uni)
    collected = []
    insert = lambda rows: collected.extend(r["crz_id"] for r in rows)  # noqa: E731

    found, blocked = h.walk_window(reader, insert,
                                   date(2020, 5, 1), date(2020, 5, 31),
                                   pace=0, page_soft_cap=5, retries=3)

    all_ids = {i for ids in uni.values() for i in ids}
    assert set(collected) == all_ids          # every amended id captured, none lost
    assert blocked == []                       # nothing left blocked
    assert reader.max_page <= 5 - 1            # never paged past the soft cap → no deep offset


def test_blocked_window_does_not_abort_the_walk():
    # June stalls on every page; July is fine. The walk must skip June (blocked)
    # and still capture July — no global abort.
    def reader(od, do, page):
        if od.month == 6:
            raise TimeoutError("stall")
        if od.month == 7 and od.day <= 1 <= do.day:
            ids = [7000, 7001, 7002]
            return [{"crz_id": i, "doplnena": True}
                    for i in ids[page * h.ROWS_PER_PAGE:(page + 1) * h.ROWS_PER_PAGE]]
        return []

    collected, blocked_all = [], []
    insert = lambda rows: collected.extend(r["crz_id"] for r in rows)  # noqa: E731

    for yy, mm in [(2020, 6), (2020, 7)]:
        od = date(yy, mm, 1)
        do = date(yy, mm, calendar.monthrange(yy, mm)[1])
        _, blocked = h.walk_window(reader, insert, od, do, pace=0,
                                   page_soft_cap=5, retries=3)
        blocked_all += [(mm, b) for b in blocked]

    june_blocked = [b for b in blocked_all if b[0] == 6]
    assert len(june_blocked) == 30                 # every June day tried, then blocked
    assert set(collected) == {7000, 7001, 7002}    # July captured despite June blocked


class _MemCheckpoint:
    """In-memory stand-in for the DB-backed window checkpoint (D-061)."""
    def __init__(self):
        self.d = {}

    def status(self, od, do):
        return self.d.get((od, do))

    def mark(self, od, do, status):
        self.d[(od, do)] = status


def test_window_resume_skips_resolved_windows():
    # D-061: a heavy month that couldn't finish in one run must resume, not restart.
    # After a full checkpointed walk, a second walk re-reads NOTHING (every window
    # is recorded 'done' or 'split') — the property that lets 2020-04 make progress
    # across sessions instead of looping on page 0.
    per_day = {d: (25 if d % 3 else 5) for d in range(1, 32)}
    uni = _month_universe(5, per_day)
    cp = _MemCheckpoint()

    first = []
    h.walk_window(_Reader(uni), lambda rows: first.extend(r["crz_id"] for r in rows),
                  date(2020, 5, 1), date(2020, 5, 31),
                  pace=0, page_soft_cap=5, retries=3, checkpoint=cp)
    all_ids = {i for ids in uni.values() for i in ids}
    assert set(first) == all_ids               # full walk captured everything

    reads, inserted = [], []
    def counting_read(od, do, page):
        reads.append((od, do, page))
        return _Reader(uni)(od, do, page)
    h.walk_window(counting_read, lambda rows: inserted.extend(rows),
                  date(2020, 5, 1), date(2020, 5, 31),
                  pace=0, page_soft_cap=5, retries=3, checkpoint=cp)
    assert reads == []                         # nothing re-fetched on resume
    assert inserted == []                      # nothing re-inserted


def test_a_single_short_window_never_splits():
    # a small month returns short on page 0 → no split, no blocked, one read
    reader = _Reader(_month_universe(3, {1: 4}))
    collected = []
    insert = lambda rows: collected.extend(r["crz_id"] for r in rows)  # noqa: E731
    found, blocked = h.walk_window(reader, insert, date(2020, 3, 1), date(2020, 3, 31),
                                   pace=0, page_soft_cap=5, retries=3)
    assert blocked == []
    assert reader.max_page == 0
    assert len(collected) == 4

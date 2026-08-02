"""Fetch CRZ pages that sit behind the site's bot-protection challenge.

Why this exists (2026-07-27): the `/doplnene-zmluvy/` listing endpoint stopped
answering plain `urllib` requests. The server does not 403 — it holds the
connection open and never replies, so the caller hangs until timeout. Diagnosed:
the site gates that endpoint behind an F5 `TS...` cookie + JavaScript challenge.
Evidence — homepage and `/zmluva/<id>/` pages still answer `urllib` in ~0.2 s,
ONLY the listing hangs, and it loads normally in a real browser. A browser passes
because it runs the challenge JS; a stdlib client cannot.

So this fetcher drives a real Chromium via Playwright and returns rendered HTML —
a drop-in replacement for `crz_dodatky._default_fetcher` (`(url) -> str`), so
`parse_listing` is unchanged.

Robustness learned from a live run (D-059 follow-up):
  * the challenge takes ~40 s even when healthy, so the nav timeout must clear it
    with headroom — 45 s produced first-page timeouts, 90 s does not;
  * Chromium can CRASH mid-run; a dead context turned into a cascade of `Error`
    failures with no recovery. `fetch` now distinguishes a server stall (Playwright
    TimeoutError — browser fine, let the caller split the window) from a browser
    crash (Playwright Error — tear down and relaunch, then retry once);
  * a challenge/interstitial page carries no results table AND not the listing
    header, so it is NOT mistaken for a legitimately empty page — it raises, so the
    caller retries/splits instead of silently recording zero rows.

The ~40 s is a per-REQUEST tarpit, not a one-time challenge (measured 2026-07-28,
`scripts/probe_challenge_timing.py`): the main document response itself is held
open for ~39-46 s and then returns 200 with the rows already in it — the row-wait
after `goto` is 0.0 s. A warm browser + context + page is still reused across calls
(it saves connection setup, and a crashed browser is relaunched), but it does NOT
make later pages fast: every page pays the full tarpit. The stall hits a real
Chrome the same way, so it is IP/reputation-based (triggered by sustained
automated paging), not a TLS-fingerprint or JS gate — carrying the warm cookie
over plain HTTP times out identically (`scripts/test_cookie_reuse.py`), and a
larger page size is not honored (`scripts/probe_pagesize.py`). The only levers
left are a different source IP or waiting for the reputation to decay; absent
those, the harvest simply grinds (resumable, no main-DB lock). Not thread-safe
beyond the lock.

Install (Windows):  pip install playwright  &&  python -m playwright install chromium
"""
from __future__ import annotations

import threading

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")

# marks a real listing page (present even when the month has no amendments)
_LISTING_MARKER = "doplnené zmluvy"

_STEALTH = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['sk-SK','sk','en-US','en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});
window.chrome = window.chrome || { runtime: {} };
"""


class ChallengePage(Exception):
    """Got an interstitial / bot-challenge page instead of the results listing."""


class BrowserFetcher:
    """Reusable browser-backed fetcher. `.fetch(url)` returns page HTML.

    A full listing page carries 20 rows; the last page of a window carries fewer
    or none. `fetch` waits for rows but does NOT raise when a page is legitimately
    empty AND carries the listing chrome — that empty page is the caller's
    end-of-window signal. It DOES raise on a challenge page or a browser crash.
    """

    def __init__(self, headful: bool = False, nav_timeout_ms: int = 90000,
                 row_selector: str = "table tbody tr", row_wait_ms: int = 25000):
        self.headful = headful
        self.nav_timeout_ms = nav_timeout_ms
        self.row_selector = row_selector
        self.row_wait_ms = row_wait_ms
        self._pw = self._browser = self._ctx = self._page = None
        self._lock = threading.Lock()

    def _ensure(self) -> None:
        if self._page is not None:
            return
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(
            headless=not self.headful,
            args=["--no-sandbox", "--disable-dev-shm-usage",
                  "--disable-blink-features=AutomationControlled"])
        self._ctx = self._browser.new_context(
            user_agent=USER_AGENT, locale="sk-SK",
            viewport={"width": 1366, "height": 900},
            extra_http_headers={"Accept-Language": "sk,en;q=0.8"})
        self._ctx.add_init_script(_STEALTH)
        self._page = self._ctx.new_page()
        self._page.set_default_timeout(self.nav_timeout_ms)

    def _teardown(self) -> None:
        for obj, meth in ((self._page, "close"), (self._ctx, "close"),
                          (self._browser, "close"), (self._pw, "stop")):
            try:
                if obj is not None:
                    getattr(obj, meth)()
            except Exception:
                pass
        self._pw = self._browser = self._ctx = self._page = None

    def fetch(self, url: str) -> str:
        from playwright.sync_api import Error as PWError, TimeoutError as PWTimeout
        with self._lock:
            for attempt in range(2):          # attempt 1 may relaunch a crashed browser
                self._ensure()
                try:
                    self._page.goto(url, wait_until="domcontentloaded",
                                    timeout=self.nav_timeout_ms)
                    has_rows = True
                    try:
                        self._page.wait_for_selector(self.row_selector,
                                                     timeout=self.row_wait_ms)
                    except PWTimeout:
                        has_rows = False       # empty page OR challenge — decide below
                    html = self._page.content()
                    if not has_rows and _LISTING_MARKER not in html.lower():
                        raise ChallengePage(url)   # not the real listing → caller splits/retries
                    return html
                except PWTimeout:
                    raise                      # server stalled this window; browser is fine
                except ChallengePage:
                    raise
                except PWError:                # browser/context crashed → relaunch, retry once
                    self._teardown()
                    if attempt == 1:
                        raise
            raise RuntimeError("unreachable")

    def close(self) -> None:
        self._teardown()

    def __enter__(self):
        self._ensure()
        return self

    def __exit__(self, *exc):
        self.close()


def browser_fetcher(url: str) -> str:
    """One-shot: launch, fetch, close. Fine for a single page or the self-test;
    use BrowserFetcher for a walk so the challenge is paid once."""
    bf = BrowserFetcher()
    try:
        return bf.fetch(url)
    finally:
        bf.close()

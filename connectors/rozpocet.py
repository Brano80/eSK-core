"""Budget-outturn connector — rozpocet.sk REST API (MF SR's official portal).

Supplies the ROW control Eᵢ for the money-flow reconciliation: a body's actual
total expenditure per budget year. Verified 2026-07-26 (docs/reconciliation-
milestone.md §6): open REST JSON, no auth, per-chapter, monthly, with actual
execution (`SKUTOCNOSŤ`) populated for closed periods.

Design (same discipline as the other connectors):
  * stdlib only; the fetch layer is a single injectable function so tests NEVER
    hit the network — they replay captured JSON.
  * The register hands two UNLABELLED rows per chapter: revenue, then expenditure.
    Order is a convention, and a convention relied on blindly is how D-033 lost
    data. So `parse_chapters` does not trust the order — it decides which row is
    expenditure by which row-sum matches the independent SpoluV total, and REFUSES
    (raises) if neither does.
  * Nothing here writes to the DB or maps to IČO; that is the engine's job. This
    module only turns bytes into rows.
"""
from __future__ import annotations

import json
import urllib.request
from typing import Callable, Optional

BASE = "https://rozpocet.sk/rest/api"
USER_AGENT = "eSK/0.1 (research)"
Fetcher = Callable[[str], str]

# how close the expenditure-row sum must sit to the independent SpoluV total for
# the row convention to be accepted (the two are the same quantity from two paths,
# so they agree to well under a percent; 2 % is a generous refusal threshold)
CONVENTION_TOL = 0.02


def chapters_url(year: int, month: int = 12) -> str:
    """Per-chapter approved/adjusted/actual, revenue and expenditure."""
    return f"{BASE}/rozpocet/rozpoctyPodorganizaciiVSOrg/0/{int(year)}/{int(month)}"


def total_expenditure_url(year: int, month: int = 12) -> str:
    """The independent total (Spolu Výdavky) used to anchor the row convention."""
    return f"{BASE}/rozpocet/rozpocetSumarVSOrg/0/{int(year)}/{int(month)}?EKV=SpoluV&DRH=21"


def _default_fetcher(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/json",
                                               "Referer": "https://rozpocet.sk/"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8")


def _actual(row: Optional[dict]) -> Optional[float]:
    if not row:
        return None
    return (row.get("hodnoty") or {}).get("SKUTOCNOST")


def total_expenditure(payload_text: str) -> Optional[float]:
    """Pull the SpoluV actual from the summary endpoint's payload."""
    doc = json.loads(payload_text)
    pl = doc.get("payload") or []
    if isinstance(pl, list) and pl:
        return _actual(pl[0])
    return None


def parse_chapters(payload_text: str, spolu_v_actual: float) -> list[dict]:
    """Turn the per-chapter payload into expenditure rows, convention-guarded.

    `spolu_v_actual` is the independent total-expenditure figure for the same
    (year, month). We sum each positional row across all chapters; whichever
    position's sum matches `spolu_v_actual` IS the expenditure row. If neither
    matches within CONVENTION_TOL the layout has changed and we raise rather than
    mislabel money.
    """
    doc = json.loads(payload_text)
    payload = doc.get("payload") or {}
    if not payload:
        raise ValueError("empty budget payload")

    # sum each positional slot's actual across chapters
    slot_sums: dict[int, float] = {}
    for rows in payload.values():
        for idx, row in enumerate(rows or []):
            a = _actual(row)
            if a is not None:
                slot_sums[idx] = slot_sums.get(idx, 0.0) + a
    if not slot_sums:
        raise ValueError("no SKUTOCNOSŤ values in budget payload")

    if not spolu_v_actual:
        raise ValueError("no SpoluV total to anchor the revenue/expenditure order")
    exp_slot = min(slot_sums, key=lambda i: abs(slot_sums[i] - spolu_v_actual))
    rel = abs(slot_sums[exp_slot] - spolu_v_actual) / abs(spolu_v_actual)
    if rel > CONVENTION_TOL:
        raise ValueError(
            f"expenditure row cannot be identified: closest slot {exp_slot} sums "
            f"to {slot_sums[exp_slot]:,.0f} vs SpoluV {spolu_v_actual:,.0f} "
            f"({rel:.1%} off > {CONVENTION_TOL:.0%}) — layout changed, refusing")

    out = []
    for code, rows in payload.items():
        rows = rows or []
        if exp_slot >= len(rows) or rows[exp_slot] is None:
            continue
        row = rows[exp_slot]
        h = row.get("hodnoty") or {}
        out.append({
            "chapter_code": str(row.get("kodOrganizacie") or code),
            "chapter_name": row.get("nazovOrganizacie"),
            "year": row.get("rok"),
            "month": row.get("mesiac"),
            "expenditure_actual": h.get("SKUTOCNOST"),
            "expenditure_approved": h.get("SCHVALENY"),
            "expenditure_adjusted": h.get("UPRAVENY"),
        })
    return out


def fetch_year(year: int, month: int = 12,
               fetcher: Fetcher = _default_fetcher) -> list[dict]:
    """Fetch + parse one (year, month): the full expenditure-per-chapter list.

    Two calls: the chapters payload and the SpoluV anchor. Live path only — tests
    call parse_chapters/total_expenditure on fixtures directly."""
    spolu = total_expenditure(fetcher(total_expenditure_url(year, month)))
    return parse_chapters(fetcher(chapters_url(year, month)), spolu)


# --- organisation tree: which chapter each paying body rolls up to ----------
# The budget is per-CHAPTER, but § 5b invoices are published by individual bodies —
# a ministry AND its subordinate orgs (DataCentrum, Štátna pokladnica, …), each
# with its own IČO. To reconcile at the chapter level we need org → chapter, and
# rozpocet's org tree is the authoritative hierarchy. It carries NO IČO (internal
# codes only), so the bridge to our payer IČOs is by NAME — but on distinctive
# sub-org names, which is low-ambiguity.

def org_tree_url(year: int) -> str:
    return f"{BASE}/organizacie/info/SK/VS/0/{int(year)}/2"


def parse_org_tree(payload_text: str, chapter_codes) -> list[dict]:
    """Flatten the org tree to {org_name, chapter_code, chapter_name}, one row per
    org (chapters included). Each org is tagged with the chapter it descends from —
    the ancestor whose `kod` is one of the known budget chapter codes."""
    doc = json.loads(payload_text, strict=False)
    payload = doc.get("payload")
    codes = {str(c) for c in chapter_codes}
    out: list[dict] = []

    def walk(node, chapter):
        if not isinstance(node, dict):
            return
        kod = str(node.get("kod") or "")
        name = node.get("nazov")
        ch = (kod, name) if kod in codes else chapter
        if ch and name:
            out.append({"org_name": name, "chapter_code": ch[0],
                        "chapter_name": ch[1]})
        for child in node.get("podurovne") or []:
            walk(child, ch)

    roots = payload if isinstance(payload, list) else [payload]
    for r in roots:
        walk(r, None)
    return out


def fetch_org_tree(year: int, chapter_codes,
                   fetcher: Fetcher = _default_fetcher) -> list[dict]:
    return parse_org_tree(fetcher(org_tree_url(year)), chapter_codes)


# --- economic-class decomposition (M1) --------------------------------------
# Total expenditure mixes payroll, transfers and interest with the part that is
# actually invoiced — goods & services (EKV 630) and capital (EKV 700). § 5b
# invoices can only reconcile against the invoiced part, so M1 fetches those two
# lines per chapter and reconciles observed against their sum, leaving the rest a
# separately-named category. This reads the budget's own structure; it estimates
# nothing. Verified live 2026-07-26: MO SR 2023 total €2,133M = goods/services
# €556.8M + capital €640.1M + €936M payroll/transfers/interest.
PURCHASABLE_EKV = ("630", "700")   # goods & services, capital


def chapter_ekv_url(chapter_code, year: int, month: int, ekv: str) -> str:
    return (f"{BASE}/rozpocet/rozpocetSumarVSOrg/{chapter_code}/{int(year)}/"
            f"{int(month)}?EKV={ekv}&DRH=21")


def _ekv_actual(payload_text: str) -> Optional[float]:
    doc = json.loads(payload_text)
    pl = doc.get("payload") or []
    return _actual(pl[0]) if pl else None


def fetch_purchasable(chapter_codes, year: int, month: int = 12,
                      fetcher: Fetcher = _default_fetcher) -> dict:
    """Per-chapter {goods_services, capital} actuals. One call per (chapter, class),
    so it is polite-but-many — a once-per-year fetch."""
    out: dict[str, dict] = {}
    for code in chapter_codes:
        code = str(code)
        gs = _ekv_actual(fetcher(chapter_ekv_url(code, year, month, "630")))
        cap = _ekv_actual(fetcher(chapter_ekv_url(code, year, month, "700")))
        out[code] = {"goods_services": gs, "capital": cap}
    return out

"""Tests for registeruz.revenue_cell — deterministic template-position mapping.
Fixtures mirror the real template 699 (Úč POD) structure, verified live 2026-07-13
against /api/sablona?id=699 (income statement = table 2, 2 data columns, line 1 =
'Čistý obrat')."""
from connectors import registeruz


def _tmpl(rows, ncols=2, name="Výkaz ziskov a strát", with_balance=True):
    tabulky = []
    if with_balance:                      # aktíva=0, pasíva=1, income stmt=2 (like 699)
        tabulky += [{"nazov": {"sk": "Strana aktív"}},
                    {"nazov": {"sk": "Strana pasív"}}]
    tabulky.append({"nazov": {"sk": name}, "pocetDatovychStlpcov": ncols,
                    "riadky": [{"text": {"sk": t}, "cisloRiadku": c} for t, c in rows]})
    return {"tabulky": tabulky}


def test_cisty_obrat_maps_to_income_table_position_0():
    t = _tmpl([("Čistý obrat (časť účt. tr. 6 podľa zákona)", 1),
               ("Výnosy z hospodárskej činnosti spolu súčet (r. 03 až r. 09)", 2)])
    assert registeruz.revenue_cell(t) == (2, 0)     # table_idx 2, current period


def test_fallback_to_operating_income_when_no_net_turnover():
    t = _tmpl([("Výnosy z hospodárskej činnosti spolu súčet", 2),
               ("Tržby z predaja tovaru (604, 607)", 3)])
    assert registeruz.revenue_cell(t) == (2, 2)     # (2-1)*2 = position 2


def test_respects_column_count():
    # a 1-data-column template: line 2 current = position 1
    t = _tmpl([("Výnosy z hospodárskej činnosti spolu", 2)], ncols=1)
    assert registeruz.revenue_cell(t) == (2, 1)


def test_none_when_no_income_statement():
    t = {"tabulky": [{"nazov": {"sk": "Strana aktív"}, "riadky": []}]}
    assert registeruz.revenue_cell(t) is None

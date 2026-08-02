"""The IČO check digit — a typo detector that needs no data.

A Slovak IČO is not an arbitrary number: its eighth digit is a modulo-11 checksum
over the first seven (inherited from the Czechoslovak register). So a mistyped or
OCR-mangled identifier can be spotted with arithmetic alone, before any lookup.

Measured against 34,117 real RPO records: 34,095 pass — 99.94 %. That is what
makes it useful, and also why a failure is a SIGNAL and never a conclusion. Twenty-two
real entities fail it. Nothing may be deleted, rejected or hidden on this basis;
it exists to rank evidence, e.g. when one contested spelling names several IČOs and
three of them are digit-manglings of the fourth (D-042 found exactly that: the
spelling 'Železničná spoločnosť Slovensko, a.s.' pointed at 35914939 alongside
35914839, 35914959 and 03591493 — all checksum-invalid, all seen exactly once).
"""
from __future__ import annotations

_WEIGHTS = (8, 7, 6, 5, 4, 3, 2)


def ico_checksum_ok(ico: str | None) -> bool:
    """True when the 8th digit is the modulo-11 check digit of the first seven.

    False for anything that is not 8 digits — the caller should normalise first
    (entity.resolve.norm_ico), so a False here means 'the digits disagree', not
    'the input was odd'."""
    if not ico or len(ico) != 8 or not ico.isdigit():
        return False
    m = sum(int(d) * w for d, w in zip(ico[:7], _WEIGHTS)) % 11
    check = 1 if m == 0 else (0 if m == 1 else 11 - m)
    return check % 10 == int(ico[7])


def sql_ico_checksum_ok(col: str) -> str:
    """SQL twin. Same arithmetic, so a set-based pass agrees with the Python one."""
    digits = " + ".join(
        f"CAST(substr({col}, {i + 1}, 1) AS INTEGER) * {w}"
        for i, w in enumerate(_WEIGHTS))
    m = f"(({digits}) % 11)"
    check = (f"CASE WHEN {m} = 0 THEN 1 WHEN {m} = 1 THEN 0 ELSE 11 - {m} END")
    return (f"CASE WHEN {col} IS NULL OR NOT regexp_matches({col}, '^[0-9]{{8}}$') "
            f"THEN FALSE ELSE ({check}) % 10 = CAST(substr({col}, 8, 1) AS INTEGER) END")

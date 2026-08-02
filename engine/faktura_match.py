"""Link a realised payment (faktura) to the contract it settles.

Spike result 2026-07-22, measured on the live register BEFORE any invoice was
loaded:

  * The direct join is DEAD. `faktura.zmluva_id` is the publisher's internal
    accounting number, not the `contract_number` it files in CRZ. ŠP's invoice
    number "1514000002" matches nothing; ŠP's CRZ numbers are free text
    ("17_2026", "D13 ZoV").
  * What links them is the PARTY PAIR: buyer IČO (objednavatel) + supplier IČO
    (dodavatel). 56% of CRZ party-pairs carry exactly one contract, so an invoice
    for such a pair resolves cleanly. The other 44% need a tiebreak on amount and
    date; the worst pair shares 4,491 contracts.

Design, in the house style: resolve where the evidence is unambiguous, REFUSE
otherwise. No link is asserted at confidence 1.0, and a payment that cannot be
placed gets method='none' and a NULL crz_id — a stated non-answer, not a guess.

Pure functions over rows; the SQL that feeds them lives in scripts/match_faktury.py.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

CONF = {"pair_unique": 0.90, "pair_amount_date": 0.75}
# A payment is at most the contract's total (usually a fraction); never above it
# by more than rounding. Used only to reject impossible candidates, not to score.
OVERSHOOT = 1.01


def _to_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, str) and v:
        try:
            return datetime.fromisoformat(v[:10]).date()
        except ValueError:
            return None
    return None


def resolve(invoice: dict, candidates: list[dict]) -> dict:
    """invoice: {faktura_uid, objednavatel_ico, dodavatel_ico, hodnota_eur,
                 datum_uhrady}
    candidates: contracts already filtered to the SAME party-pair, each
                {crz_id, amount_total, amount_flag, date_signed}

    Returns a faktura_contract_link row (dict). method='none' with crz_id=None
    when the payment cannot be placed on one contract."""
    uid = invoice["faktura_uid"]
    base = {"faktura_uid": uid, "crz_id": None, "confidence": None,
            "n_candidates": len(candidates), "provenance": "derived"}

    if not candidates:
        return {**base, "method": "none", "evidence": "no contract for this pair"}

    if len(candidates) == 1:
        c = candidates[0]
        return {**base, "crz_id": c["crz_id"], "method": "pair_unique",
                "confidence": CONF["pair_unique"],
                "evidence": "sole contract between these two parties"}

    # Several contracts share the pair. Keep only those that are plausible:
    # trusted amount, signed on or before the payment, big enough to contain it.
    paid = invoice.get("hodnota_eur")
    pay_date = _to_date(invoice.get("datum_uhrady"))
    viable = []
    for c in candidates:
        if c.get("amount_flag") not in (None, "ok"):
            continue
        signed = _to_date(c.get("date_signed"))
        if signed and pay_date and signed > pay_date:
            continue
        amt = c.get("amount_total")
        if paid is not None and amt is not None and amt > 0 and paid > amt * OVERSHOOT:
            continue
        viable.append(c)

    if len(viable) == 1:
        c = viable[0]
        return {**base, "crz_id": c["crz_id"], "method": "pair_amount_date",
                "confidence": CONF["pair_amount_date"],
                "evidence": f"1 of {len(candidates)} pair-contracts survives "
                            "amount+date filter"}

    # Still ambiguous (or nothing viable) -> refuse, and say why.
    reason = ("all pair-contracts filtered out" if not viable
              else f"{len(viable)} of {len(candidates)} remain after filter")
    return {**base, "method": "none", "evidence": reason}


def link_columns() -> list[str]:
    return ["faktura_uid", "crz_id", "method", "confidence", "n_candidates",
            "evidence", "linked_at", "provenance"]

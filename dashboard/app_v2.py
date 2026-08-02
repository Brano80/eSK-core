"""eSK dashboard v2 — Evidence Graph + live contract feed.

Run:  pip install streamlit pandas streamlit-echarts
      streamlit run dashboard/app_v2.py

Left: pick a firm -> its facts, an interactive Evidence Graph (ECharts force
layout, node size = contract value, hover = provenance) and the contract
evidence with CRZ links. Right: the newest contracts from the register, each
with an Investigate button that loads that counterparty on the left.

Everything is read-only and comes through the query layer's GraphAnswer, so the
amount gate, provenance, ordinal labelling and data minimisation travel with the
payload rather than being re-implemented here.
"""
import os
import sys

import duckdb
import pandas as pd
import streamlit as st

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from query import esk_api as api                    # noqa: E402
from entity.resolve import norm_ico                  # noqa: E402
from dashboard.echarts_graph import build_graph_option   # noqa: E402

try:
    from streamlit_echarts import st_echarts
except ImportError:
    st_echarts = None

DB = "data/fineco.duckdb"
st.set_page_config(page_title="eSK", layout="wide",
                   initial_sidebar_state="collapsed")

st.markdown("""<style>
#MainMenu, footer, header {visibility: hidden;}
.block-container {padding-top: 2.2rem; padding-bottom: 2rem; max-width: 1500px;}
div[data-testid="stMetricValue"] {font-size: 1.5rem;}
.esk-card {background:#FFF; border:1px solid #E3E5E8; border-radius:12px;
           padding:12px 14px; margin-bottom:10px;}
.esk-badge {display:inline-block; background:#E6F1FB; color:#0C447C;
            border-radius:999px; padding:2px 10px; font-size:12px;}
.esk-muted {color:#6B6F76; font-size:12px; line-height:1.5;}
.esk-amt {color:#0C447C; font-weight:500;}
</style>""", unsafe_allow_html=True)


def _clip(text, n=64) -> str:
    """Trim at a word boundary — a label cut mid-word reads like a bug."""
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[:t.rfind(" ", 0, n)].rstrip(" ,-–") + "…"


def _sk_summary(ans) -> str:
    """Slovenský súhrn z payloadu — funguje bez modelu. Formuluje iba to, čo je
    v odpovedi; nevyvodzuje závery o žiadnej strane."""
    n = ans["nodes"][0]
    sig = ans.get("signal") or {}
    g = ans.get("gate", {})
    owners = [x for x in ans["nodes"] if x.get("kind") == "person"]
    ce = [e for e in ans["edges"] if e.get("kind") == "state_contract"]
    parts = [f"{n.get('label')} (IČO {n.get('ico')}, ESA {n.get('esa2010')})."]
    if sig.get("value") is not None:
        parts.append(
            f"Intenzita štátnych zmlúv je {sig['value']}× — ordinálny ukazovateľ: "
            f"zmluvy PODPÍSANÉ v rokoch, za ktoré poznáme obrat, delené tým obratom. "
            f"Nie je to podiel platieb, lebo zmluva je záväzok, nie úhrada.")
        parts.append(
            f"Životne evidujeme €{(sig.get('lifetime_state_eur') or 0)/1e6:,.1f} M "
            f"v štátnych zmluvách oproti obratu "
            f"€{(sig.get('recent_revenue_eur') or 0)/1e6:,.1f} M.")
    else:
        parts.append("Pre túto firmu nemáme rozlíšený obrat, takže intenzita sa neuvádza.")
    if owners:
        parts.append(f"Register partnerov verejného sektora uvádza "
                     f"{len(owners)} konečných užívateľov výhod (bez dátumu narodenia).")
    if ce:
        top = max(ce, key=lambda e: e.get("amount_total_eur") or 0)
        parts.append(
            f"V grafe je {len(ce)} zmlúv s dôveryhodnou sumou, najväčšia "
            f"€{(top.get('amount_total_eur') or 0)/1e6:,.2f} M "
            f"({_clip(top.get('subject'))}), CRZ {top.get('crz_id')}. "
            f"Ďalších {g.get('contracts_excluded_untrusted', 0)} sumu neuvádza, "
            f"tak ich nezobrazujeme.")
    parts.append("Každé číslo má odkaz na register — over si ho priamo v CRZ.")
    return " ".join(parts)


@st.cache_resource
def _con():
    return duckdb.connect(DB, read_only=True)


def q(sql, params=None):
    return _con().execute(sql, params or []).df()


# ---------------------------------------------------------------- header ----
try:
    k = q("""SELECT (SELECT COUNT(*) FROM crz_contract) c,
                    (SELECT COUNT(*) FROM er_entity) e,
                    (SELECT MAX(dump_date) FROM crz_raw) AS as_of""").iloc[0]
except Exception as ex:
    st.error(f"Databáza sa nedá otvoriť (read-only) — možno beží sync. ({ex})")
    st.stop()

h1, h2 = st.columns([3, 2])
with h1:
    st.markdown("## eSK — digitálne dvojča slovenského ekonomického a finančného systému")
    st.markdown(f"<span class='esk-badge'>dáta k {k.as_of}</span> "
                f"<span class='esk-muted'>· {int(k.c):,} zmlúv · "
                f"{int(k.e):,} entít · proveniencia na každom čísle</span>",
                unsafe_allow_html=True)
with h2:
    st.markdown("<div class='esk-muted' style='text-align:right;padding-top:26px'>"
                "Sumy sú zmluvné (zmluva ≠ platba) → intenzita je ordinálna.<br>"
                "Signály sú položky na preverenie s dôkazmi; model nevyvodzuje "
                "závery o žiadnej strane.</div>", unsafe_allow_html=True)
st.divider()

if "eid" not in st.session_state:
    st.session_state.eid = None

left, right = st.columns([2.3, 1], gap="large")

# ------------------------------------------------------------------ feed ----
with right:
    st.markdown("#### Nové zmluvy v registri")
    st.markdown("<div class='esk-muted'>Najnovšie zverejnené, po amount-gate. "
                "Tlačidlo Preskúmať načíta protistranu vľavo.</div>",
                unsafe_allow_html=True)
    st.write("")
    try:
        feed = q("""
            SELECT c.crz_id, c.date_published, f.amount_total AS amt,
                   c.subject, c.party1_name, c.party2_name, c.party2_ico
            FROM crz_contract c JOIN crz_amount_flag f ON f.crz_id = c.crz_id
            WHERE f.flag = 'ok' AND f.amount_total >= 100000
            ORDER BY c.date_published DESC NULLS LAST LIMIT 10""")
    except Exception:
        feed = pd.DataFrame()
    for _, r in feed.iterrows():
        subj = str(r.subject or "—")[:70]
        supplier = str(r.party2_name or "—")[:44]
        st.markdown(
            f"<div class='esk-card'><div class='esk-muted'>"
            f"{str(r.date_published)[:10]} · CRZ {int(r.crz_id)}</div>"
            f"<div style='margin:4px 0'>{subj}</div>"
            f"<div class='esk-amt'>€{(r.amt or 0)/1e6:,.2f} M</div>"
            f"<div class='esk-muted'>dodávateľ: {supplier}</div></div>",
            unsafe_allow_html=True)
        if r.party2_ico and st.button("Preskúmať", key=f"inv{int(r.crz_id)}",
                                      use_container_width=True):
            st.session_state.eid = str(r.party2_ico)
            st.rerun()

# ---------------------------------------------------------------- profile ---
with left:
    names = q("""SELECT entity_id, canonical_name FROM entity_state_dependence
                 WHERE canonical_name IS NOT NULL
                 ORDER BY lifetime_state DESC NULLS LAST LIMIT 4000""")
    opts = names.entity_id.tolist()
    nmap = dict(zip(opts, names.canonical_name.tolist()))
    default = 0
    # D-047: normalise the typed IČO the one canonical way, not with a bare
    # zfill(8) that mishandles 9-digit-leading-zero and non-numeric input.
    typed_ico = norm_ico(str(st.session_state.eid)) if st.session_state.eid else None
    if typed_ico:
        hit = q("SELECT entity_id FROM er_entity WHERE ico_norm = ?", [typed_ico])
        if len(hit) and hit.entity_id.iloc[0] in opts:
            default = opts.index(int(hit.entity_id.iloc[0]))
    eid = st.selectbox("Firma", options=opts, index=default,
                       format_func=lambda i: nmap.get(i, str(i)))

    ans = api.entity_profile(str(int(eid)), conn=_con())
    if "error" in ans:
        st.warning(ans["error"])
        st.stop()
    node, sig = ans["nodes"][0], (ans.get("signal") or {})
    g = ans.get("gate", {})

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Intenzita", f"{sig.get('value') if sig.get('value') is not None else '—'}×",
              help="Ordinálne: zmluvy podpísané ÷ obrat za tie roky. Nie platobný podiel.")
    c2.metric("Štátne zmluvy (životne)", f"€{(sig.get('lifetime_state_eur') or 0)/1e6:,.1f} M")
    c3.metric("Obrat (posl. roky)", f"€{(sig.get('recent_revenue_eur') or 0)/1e6:,.1f} M")
    c4.metric("Bucket", sig.get("bucket") or "—")
    st.markdown(f"<span class='esk-muted'>IČO {node.get('ico')} · ESA "
                f"{node.get('esa2010')} · {g.get('contracts_shown', 0)} "
                f"zmlúv s dôveryhodnou sumou, {g.get('contracts_excluded_untrusted', 0)} "
                f"bez nej (rámcové dohody a dodatky často sumu neuvádzajú — "
                f"nezobrazujeme ju, kým jej neveríme)</span>",
                unsafe_allow_html=True)

    st.markdown("#### Dôkazový graf")
    if st_echarts is None:
        st.info("Nainštaluj `pip install streamlit-echarts` pre interaktívny graf.")
    else:
        st_echarts(options=build_graph_option(ans), height="520px",
                   key=f"g{eid}")

    exp_key = f"exp{eid}"
    if st.button("Vysvetliť graf", key=f"btn{eid}"):
        from query import crew, graph_answer as ga
        with st.spinner("Formulujem…"):
            prompt = ga.narration_prompt(ans) + "\n\nOdpovedz po SLOVENSKY."
            txt = crew.gemma_model_call(prompt)
            src = "lokálna Gemma (Ollama)"
            if not txt:
                txt = _sk_summary(ans)
                src = "deterministický súhrn — Ollama nebeží"
        st.session_state[exp_key] = (txt, src)
    if st.session_state.get(exp_key):
        txt, src = st.session_state[exp_key]
        st.info(txt)
        st.caption(f"zdroj: {src} · model iba formuluje payload — čísla, "
                   "proveniencia a rámovanie sú z databázy, nie z modelu")

    ce = [e for e in ans["edges"] if e["kind"] == "state_contract"]
    if ce:
        st.markdown("#### Zmluvy — dôkaz s odkazom na register")
        st.dataframe(pd.DataFrame([{
            "M€": (e.get("amount_total_eur") or 0) / 1e6,
            "podpis": e.get("date_signed"), "predmet": e.get("subject"),
            "CRZ": e.get("source_url")} for e in ce]),
            width="stretch", hide_index=True,
            column_config={"CRZ": st.column_config.LinkColumn(
                "CRZ", display_text="zmluva ↗")})
    # --- REALISED PAYMENTS (§ 5b invoices) ----------------------------------
    # Kept visually separate from contracts on purpose: everything above is a
    # COMMITMENT (signed, ordinal), this is money that actually moved. Conflating
    # the two is the single easiest way to publish a wrong figure.
    pay = None
    if node.get("ico"):
        try:
            pay = api.supplier_payments(str(node["ico"]), conn=_con())
        except Exception:
            pay = None
    if pay and not pay.get("error"):
        psig = pay.get("signal") or {}
        cov = pay.get("coverage") or {}
        st.markdown("#### Skutočne uhradené faktúry")
        if psig.get("total_eur"):
            p1, p2, p3 = st.columns(3)
            p1.metric("Uhradené spolu", f"€{psig['total_eur']/1e6:,.2f} M",
                      help="Realizované platby z načítaných § 5b feedov — "
                           "NIE zmluvný záväzok.")
            p2.metric("Verejných orgánov", psig.get("public_bodies", 0))
            p3.metric("Faktúr", f"{psig.get('invoices', 0):,}")
            st.dataframe(pd.DataFrame([{
                "orgán": b["public_body"], "€": b["eur"],
                "faktúr": b["invoices"], "od": b["first_payment"],
                "do": b["last_payment"]} for b in pay.get("paid_by", [])]),
                width="stretch", hide_index=True)
            st.markdown(
                f"<span class='esk-muted'>Pokrytie: {cov.get('public_bodies_covered','?')} "
                f"verejných orgánov, {cov.get('invoices',0):,} faktúr. "
                f"<b>Toto je suma od TÝCHTO orgánov, nie od štátu ako celku.</b> "
                f"Stornované faktúry vylúčené.</span>", unsafe_allow_html=True)
        else:
            st.markdown(
                f"<span class='esk-muted'>Žiadne faktúry v načítaných feedoch "
                f"({cov.get('public_bodies_covered','?')} orgánov). To neznamená, "
                f"že firma nedostala nič — znamená to, že tieto orgány jej "
                f"nefakturovali, alebo ich feed ešte nemáme. Napr. stavebné firmy "
                f"platí rezort dopravy, ktorého feed zatiaľ nemáme.</span>",
                unsafe_allow_html=True)

        # Where the payment data actually IS. Without this the section reads as
        # "we have nothing" on the biggest contractors, when in fact we have
        # exact figures — just for other suppliers.
        with st.expander("Kde platby máme — dodávatelia naprieč viacerými orgánmi"):
            try:
                xb = api.cross_body_suppliers(min_bodies=3, top_n=15, conn=_con())
                st.dataframe(pd.DataFrame([{
                    "dodávateľ": i["name"], "orgánov": i["public_bodies"],
                    "faktúr": i["invoices"], "€": i["eur"]}
                    for i in xb.get("items", [])]),
                    width="stretch", hide_index=True)
                st.caption("Predaj viacerým orgánom je bežný pri energiách, "
                           "telekomunikáciách a IT — štrukturálny fakt, nie signál "
                           "o žiadnej strane.")
            except Exception as ex:
                st.caption(f"(nedostupné: {ex})")

    for cav in ans.get("caveats", []):
        st.caption("· " + cav)

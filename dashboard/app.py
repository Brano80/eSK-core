"""eSK dashboard v0 — read-only Evidence Graph over the live DuckDB.

Run:   pip install streamlit pandas
       streamlit run dashboard/app.py

Every figure is register-sourced (provenance on each cell). Signals are review
items with evidence; the model draws no conclusions about any party. Contract amounts are commitments (contract != payment),
so the intensity ranking is ORDINAL, not a literal payment share.

The drilldown consumes the query layer's `entity_profile` GraphAnswer (one gated
source of truth) instead of its own SQL — the amount gate, provenance, ordinal
labeling and GDPR minimization (no DOB) all travel with the payload.
"""
import os
import re
import sys

import duckdb
import pandas as pd
import streamlit as st

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from query import esk_api as api      # noqa: E402

DB = "data/fineco.duckdb"


@st.cache_resource
def _con():
    return duckdb.connect(DB, read_only=True)


def q(sql, params=None):
    return _con().execute(sql, params or []).df()


def _safe(name: str) -> str:
    return re.sub(r'[^0-9A-Za-zÀ-ž .,&\-]', " ", str(name))[:34].strip() or "?"


st.set_page_config(page_title="eSK v0", layout="wide")
st.title("eSK — digitálne dvojča verejných financií · v0")
st.caption("Provenance na každom čísle. Signály sú položky na preverenie s dôkazmi; "
           "model nevyvodzuje závery o žiadnej strane. "
           "Sumy sú zmluvné (zmluva ≠ platba) → intenzita je ordinálna, nie platobný podiel.")

try:
    k = q("""SELECT (SELECT COUNT(*) FROM crz_contract) c,
                    (SELECT COUNT(*) FROM er_entity) e,
                    (SELECT COUNT(*) FROM entity_state_dependence WHERE bucket='ranked') r,
                    (SELECT COUNT(*) FROM entity_state_dependence WHERE bucket='flag') f""").iloc[0]
except Exception as ex:
    st.error("DB sa nedá otvoriť (read-only). Možno beží sync a drží zámok — skús "
             f"po jeho dobehnutí; alebo ešte nebežali build skripty. ({ex})")
    st.stop()

asof = q("SELECT MAX(dump_date) FROM crz_raw").iloc[0, 0]
st.caption(f"Dáta k dátumu: **{asof}** — zmluvy sa dopĺňajú denným prírastkom z CRZ.")

a, b, c, d = st.columns(4)
a.metric("Zmluvy (CRZ)", f"{int(k.c):,}")
b.metric("Entity", f"{int(k.e):,}")
c.metric("Ranked (intenzita)", f"{int(k.r):,}")
d.metric("Flags na preverenie", f"{int(k.f):,}")

t1, t2, t3 = st.tabs(["Intenzita (ranked)", "Flags (preveriť)", "Dôkazový drilldown"])

with t1:
    st.subheader("Najvyššia intenzita štátnych zmlúv")
    st.caption("intenzita × = zmluvy podpísané ÷ obrat za tie roky (ordinálne; nie platobný podiel).")
    st.dataframe(q("""
        SELECT canonical_name AS firma, ROUND(recent_revenue/1e6,1) AS "obrat M€",
               rev_years AS roky, ROUND(dep_recent,1) AS "intenzita ×",
               ROUND(lifetime_state/1e6,1) AS "zmluvy životne M€"
        FROM entity_state_dependence WHERE bucket='ranked'
        ORDER BY dep_recent DESC LIMIT 300"""),
        width='stretch', hide_index=True)

with t2:
    st.subheader("Flags — nízky obrat + veľké životné štátne zmluvy")
    st.caption("Na preverenie: živý shell / utlmená firma / artefakt rozlíšenia / chyba sumy. Nie záver.")
    st.dataframe(q("""
        SELECT canonical_name AS firma, ROUND(recent_revenue/1e3,0) AS "obrat €k",
               ROUND(recent_state/1e6,2) AS "nedávne zmluvy M€",
               ROUND(lifetime_state/1e6,1) AS "životne M€"
        FROM entity_state_dependence WHERE bucket='flag'
        ORDER BY lifetime_state DESC LIMIT 300"""),
        width='stretch', hide_index=True)

with t3:
    st.subheader("Dôkazový drilldown — sleduj peniaze s provenienciou")
    st.caption("Jedna zdrojová pravda: query layer `entity_profile` (amount-gate, "
               "provenance, ordinálne značenie a bez dátumu narodenia sú v payloade).")
    names = q("""SELECT entity_id, canonical_name FROM entity_state_dependence
                 ORDER BY lifetime_state DESC LIMIT 4000""")
    name_map = dict(zip(names.entity_id.tolist(), names.canonical_name.tolist()))
    # key on entity_id (homonym firms no longer collide); display the name
    eid = st.selectbox("Vyber firmu", options=names.entity_id.tolist(),
                       format_func=lambda i: name_map.get(i, str(i)))

    ans = api.entity_profile(str(int(eid)), conn=_con())
    if "error" in ans:
        st.warning(ans["error"])
        st.stop()

    node = ans["nodes"][0]
    sig = ans.get("signal", {})
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Obrat (posl. roky)", f"€{(sig.get('recent_revenue_eur') or 0)/1e6:,.1f} M")
    m2.metric("Intenzita ×", f"{sig.get('value') if sig.get('value') is not None else '—'}")
    m3.metric("Životné zmluvy", f"€{(sig.get('lifetime_state_eur') or 0)/1e6:,.1f} M")
    m4.metric("Bucket", sig.get("bucket") or "—")
    st.caption(f"ESA {node.get('esa2010')} · IČO {node.get('ico')} · {(sig.get('note') or '')[:110]}")

    persons = [n for n in ans["nodes"] if n["kind"] == "person"]
    if persons:
        st.markdown("**Koneční užívatelia výhod (RPVS — deklarácia; dátum narodenia sa nezobrazuje):**")
        st.dataframe(pd.DataFrame([{
            "vlastník": p["label"], "verejný činiteľ": p.get("public_official"),
            "štátna príslušnosť": p.get("nationality")} for p in persons]),
            width='stretch', hide_index=True)

    cedges = [e for e in ans["edges"] if e["kind"] == "state_contract"]
    g = ans.get("gate", {})
    st.markdown(f"**Zmluvy (dôkaz — amount-gate; vylúčené netrusted sumy: "
                f"{g.get('contracts_excluded_untrusted', '?')}):**")
    if cedges:
        cdf = pd.DataFrame([{
            "M€": (e.get("amount_total_eur") or 0) / 1e6, "podpis": e.get("date_signed"),
            "predmet": e.get("subject"), "flag": e.get("amount_flag"),
            "CRZ": e.get("source_url")} for e in cedges])
        st.dataframe(cdf, width='stretch', hide_index=True,
                     column_config={"CRZ": st.column_config.LinkColumn("CRZ", display_text="zmluva ↗")})
        st.markdown("**Dôkazový graf (top zmluvy):**")
        dot = ["digraph{rankdir=LR;bgcolor=transparent;node[shape=box,style=rounded,fontsize=10];edge[fontsize=9];"]
        dot.append(f'"{_safe(node["label"])}" [style="rounded,filled",fillcolor="#e8eef7"];')
        for e in cedges[:7]:
            amt = (e.get("amount_total_eur") or 0) / 1e6
            tgt = _safe(e.get("subject") or f'zmluva {e.get("crz_id")}')
            dot.append(f'"{_safe(node["label"])}" -> "{tgt}" [label="{amt:,.2f} M€"];')
        dot.append("}")
        st.graphviz_chart("\n".join(dot))
    else:
        st.info("Žiadne dôveryhodné zmluvy po amount-gate (alebo CRZ/ER ešte nebežali).")

    for cav in ans.get("caveats", []):
        st.caption("⚠ " + cav)

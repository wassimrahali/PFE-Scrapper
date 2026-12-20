"""
PFE Assistant - interface web Streamlit (PostgreSQL, déployable sur Railway).
Lancement local :  streamlit run app.py
Variables : DATABASE_URL, APP_PASSWORD (obligatoire), GMAIL_APP_PASSWORD (optionnel), PROFIL_NOM (optionnel)
"""
import csv
import hmac
import io
import os

import pandas as pd
import streamlit as st

import core
from core import JOB, STATUTS

st.set_page_config(page_title="PFE Assistant", page_icon="🎓", layout="wide")

st.markdown("""
<style>
.block-container {padding-top: 1.2rem;}
.hdr {background:#0b132b;border-bottom:3px solid #00b8a3;border-radius:10px;padding:14px 20px;margin-bottom:10px;}
.hdr h2 {color:white;margin:0;font-size:1.6rem;}
.hdr p {color:#9db4e8;margin:2px 0 0 0;}
</style>
""", unsafe_allow_html=True)


# ---------------- Accès protégé (l'appli peut envoyer des emails : jamais publique) ----------------
def gate():
    pw = os.environ.get("APP_PASSWORD")
    if not pw:
        st.error("Variable d'environnement APP_PASSWORD manquante : définis-la sur Railway pour protéger l'application.")
        st.stop()
    if st.session_state.get("auth"):
        return
    st.markdown('<div class="hdr"><h2>PFE Assistant</h2><p>Accès privé</p></div>', unsafe_allow_html=True)
    with st.form("login"):
        p = st.text_input("Mot de passe", type="password")
        ok = st.form_submit_button("Entrer", type="primary")
    if ok:
        if hmac.compare_digest(p.encode(), pw.encode()):
            st.session_state["auth"] = True
            st.rerun()
        st.error("Mot de passe incorrect.")
    st.stop()


gate()


@st.cache_resource
def _init():
    core.init_db()
    return True


try:
    _init()
except Exception as ex:
    st.error(f"Connexion PostgreSQL impossible : {ex}")
    st.stop()

cfg = core.load_cfg()

# ---------------- Barre latérale : filtres + actions ----------------
with st.sidebar:
    st.header("Collecte")
    maxp = st.number_input("Clics « Afficher plus » max", 1, 400, 40)
    it_only = st.checkbox("IT uniquement", value=True)
    busy = JOB.running
    if st.button("⟳ Collecter (7 jours)", type="primary", disabled=busy, use_container_width=True):
        JOB.start("collecte", core.tache_collecte, int(maxp), it_only)
    c1, c2 = st.columns(2)
    if c1.button("Réparer emails", disabled=busy, use_container_width=True):
        JOB.start("reparation", core.tache_reparer)
    if c2.button("Recalculer scores", disabled=busy, use_container_width=True):
        with st.spinner("Recalcul…"):
            n = core.rescore()
        st.toast(f"{n} offres rescorées")
    if st.button("■ Stop", disabled=not busy, use_container_width=True):
        JOB.stop.set()

    st.header("Filtres")
    smin = st.slider("Score min", 0, 100, 0, 5)
    search = st.text_input("Recherche")
    fstat = st.selectbox("Statut", ["Tous"] + STATUTS)
    tri = st.radio("Tri", ["Score", "Plus récent"], horizontal=True)
    recent = tri == "Plus récent"


# ---------------- En-tête + suivi des tâches en direct ----------------
rows = core.fetch_offers(smin, search, fstat, recent, it_only)
top_n = sum(1 for r in rows if (r["score"] or 0) >= 60)
st.markdown(f'<div class="hdr"><h2>🎓 PFE Assistant</h2>'
            f'<p>{core.NOM_PROFIL} · Master ISID · PFE 2026-2027 &nbsp;|&nbsp; '
            f'<b style="color:#5eead4">{len(rows)} offres affichées · {top_n} top (≥60)</b></p></div>',
            unsafe_allow_html=True)


@st.fragment(run_every=2)
def job_panel():
    running = JOB.running
    if running:
        if JOB.indeterminate or not JOB.total:
            st.progress(0, text=f"{JOB.name} : recherche des offres…")
        else:
            pct = JOB.n / max(JOB.total, 1)
            st.progress(min(pct, 1.0), text=f"{JOB.n}/{JOB.total} {JOB.label} ({int(pct * 100)} %)")
    if JOB.logs and (running or st.session_state.get("show_logs")):
        st.code("\n".join(list(JOB.logs)[-12:]), language=None)
    # quand une tâche vient de finir, on recharge toute la page pour afficher les nouvelles données
    if st.session_state.get("_was_running") and not running:
        st.session_state["_was_running"] = False
        st.session_state["show_logs"] = True
        st.rerun()
    st.session_state["_was_running"] = running


job_panel()

tab_offres, tab_envoi, tab_params = st.tabs(["📋 Offres", "✉ Envoi", "⚙ Paramètres"])

# ---------------- Onglet Offres ----------------
with tab_offres:
    if not rows:
        st.info("Aucune offre. Lance une collecte depuis la barre latérale (ou baisse les filtres).")
    else:
        df = pd.DataFrame([{
            "Score": r["score"] or 0,
            "Entreprise": r["entreprise"],
            "Sujet": r["titre"],
            "Mode": r["mode"],
            "Lieu": r["lieu"],
            "Canal": "Portail" if r["portail"] else ("Email" if r["email"] else "?"),
            "Date limite": r["deadline"],
            "Publié": (r["publie"] or r["collecte"] or "")[:10],
            "Statut": r["statut"],
        } for r in rows])
        ev = st.dataframe(
            df, hide_index=True, use_container_width=True, height=380,
            on_select="rerun", selection_mode="single-row", key="offers_table",
            column_config={
                "Score": st.column_config.ProgressColumn("Score", min_value=0, max_value=100, format="%d", width="small"),
                "Sujet": st.column_config.TextColumn("Sujet", width="large"),
            })

        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        ex_rows = core.export_rows()
        if ex_rows:
            w.writerow(ex_rows[0].keys())
            w.writerows([list(r.values()) for r in ex_rows])
        st.download_button("⬇ Exporter CSV", buf.getvalue().encode("utf-8-sig"), "offres_pfe.csv", "text/csv")

        sel = ev.selection.rows
        if not sel or sel[0] >= len(rows):
            st.caption("Sélectionne une ligne pour voir le détail et préparer la candidature.")
        else:
            r = core.get_offer(rows[sel[0]]["url"])
            sc = r["score"] or 0
            color = "green" if sc >= 60 else "orange" if sc >= 35 else "gray"
            st.subheader(r["titre"])
            st.caption(f"{r['entreprise']} · {r['lieu']} · {r['mode']} · {r['duree']} · Niveau : {r['niveau']}")
            st.markdown(f":{color}[**Score {sc}/100**] — mots-clés : {r['matched'] or '-'}")
            st.markdown(f"**Email :** {r['email'] or '-'} &nbsp;&nbsp; **Limite :** {r['deadline'] or '-'}")

            b = st.columns([1, 1, 1, 2, 1])
            b[0].link_button("Ouvrir la page", r["url"], use_container_width=True)
            if r["portail"]:
                b[1].link_button("Ouvrir le portail", r["portail"], use_container_width=True)
            dest = (r["email"] or "").split(",")[0].strip()
            sujet = core.objet_email(core.NOM_PROFIL, [r])
            corps = core.corps_email(core.NOM_PROFIL, cfg.get("phone", ""), [r])
            if dest:
                b[2].link_button("✉ Brouillon email", core.mailto_link(dest, sujet, corps), use_container_width=True)
            new_stat = b[3].selectbox("Statut", STATUTS, index=STATUTS.index(r["statut"]) if r["statut"] in STATUTS else 0,
                                      key=f"stat_{r['url']}", label_visibility="collapsed")
            if b[4].button("Appliquer", use_container_width=True, key=f"apply_{r['url']}"):
                core.set_statut(r["url"], new_stat)
                st.rerun()
            if not dest and not r["portail"]:
                st.caption("Ni email ni portail détecté : candidature via la page de l'offre.")
            with st.expander("Lettre / email (bouton de copie en haut à droite)"):
                st.caption(f"Objet : {sujet}")
                st.code(corps, language=None)
            with st.expander("Texte de l'offre", expanded=True):
                st.text(r["texte"] or "")

# ---------------- Onglet Envoi ----------------
with tab_envoi:
    cv_nom = core.cv_name()
    smtp_ok = os.environ.get("SMTP_ENABLED", "1") != "0"
    pret = bool(cfg.get("smtp_user") and cv_nom) and smtp_ok
    if not smtp_ok:
        st.warning("Envoi SMTP désactivé sur cet hébergeur (ports sortants bloqués). Utilise « ✉ Brouillon email » "
                   "dans l'onglet Offres, ou lance l'appli en local (même base) pour envoyer.")
    elif not pret:
        st.warning("Configure d'abord l'adresse Gmail et ton CV dans l'onglet Paramètres.")
    st.caption("1 email par entreprise · 2 sujets IT maximum · uniquement les offres avec email, "
               "jamais celles déjà « Envoyé / Entretien / Refusé / Accepté ». Aucun envoi sans ta confirmation.")
    if st.button("Préparer l'envoi", disabled=not pret):
        st.session_state["plan"] = core.planifier(smin, recent, cfg.get("phone", ""))
        if not st.session_state["plan"]:
            tot, avec = core.counts()
            st.info(f"Aucune entreprise à contacter. Offres en base : {tot} · avec email : {avec}. "
                    + ("Clique sur « Réparer emails »." if avec == 0
                       else "Vérifie le score min et les statuts."))

    plan = st.session_state.get("plan")
    if plan:
        pdf = pd.DataFrame([{
            "Envoyer": True, "Entreprise": p["entreprise"], "Destinataire": p["dest"], "Objet": p["objet"],
            "Sujets (2 max)": " | ".join(f"{core.court(o['titre'], 45)} ({o['score']})" for o in p["offres"]),
        } for p in plan])
        edited = st.data_editor(
            pdf, hide_index=True, use_container_width=True, key="plan_editor",
            disabled=["Entreprise", "Destinataire", "Objet", "Sujets (2 max)"],
            column_config={"Envoyer": st.column_config.CheckboxColumn("Envoyer", width="small")})
        chosen = [plan[i] for i in edited.index[edited["Envoyer"]]]

        i_prev = st.selectbox("Aperçu", range(len(plan)),
                              format_func=lambda i: f"{plan[i]['entreprise']} → {plan[i]['dest']}")
        st.caption(f"Objet : {plan[i_prev]['objet']} · Pièce jointe : {cv_nom}")
        st.code(plan[i_prev]["corps"], language=None)

        pwd = os.environ.get("GMAIL_APP_PASSWORD") or st.text_input(
            "Mot de passe d'application Gmail (16 caractères, non enregistré)", type="password")
        ok = st.checkbox(f"Je confirme l'envoi de {len(chosen)} email(s) avec mon CV en pièce jointe")
        if st.button(f"✉ Envoyer maintenant ({len(chosen)})", type="primary",
                     disabled=not (ok and chosen and pwd and not JOB.running)):
            started = JOB.start("envoi", core.tache_envoi, chosen, cfg["smtp_user"], pwd.replace(" ", ""),
                                core.NOM_PROFIL, core.load_cv())
            if started:
                st.session_state["plan"] = None
                st.rerun()

# ---------------- Onglet Paramètres ----------------
with tab_params:
    with st.form("params"):
        v_user = st.text_input("Adresse Gmail d'envoi", value=cfg.get("smtp_user", ""))
        v_tel = st.text_input("Téléphone (optionnel)", value=cfg.get("phone", ""))
        st.caption(f"CV actuel : {core.cv_name() or 'aucun'}")
        v_cv = st.file_uploader("CV (PDF) à joindre", type=["pdf"])
        if st.form_submit_button("Enregistrer", type="primary"):
            core.save_cfg({"smtp_user": v_user.strip(), "phone": v_tel.strip()})
            if v_cv is not None:
                core.save_cv(v_cv.name, v_cv.getvalue())
            st.success("Paramètres enregistrés.")
            st.rerun()
    st.caption("Le mot de passe d'application Gmail se définit via la variable GMAIL_APP_PASSWORD sur Railway "
               "(ou se saisit à l'envoi). Le CV est stocké dans PostgreSQL car le disque du conteneur est éphémère.")

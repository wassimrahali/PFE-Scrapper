"""
PFE Assistant - noyau (PostgreSQL, collecte PFEBooks, scoring, emails).
Utilisé par app.py (interface Streamlit). Aucun import graphique ici.
"""
import collections
import json
import mimetypes
import os
import random
import re
import smtplib
import ssl
import threading
import time
import urllib.parse
import urllib.robotparser
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr

import psycopg2
import psycopg2.extras
import requests
from bs4 import BeautifulSoup

BASE = "https://pfebooks.com"
UA = {"User-Agent": "PFE-Assistant/1.0 (usage personnel, etudiant)"}
DELAY = 1.2  # secondes entre deux requêtes (politesse)
JOURS_MAX = 7  # ne collecter que les offres publiées durant les 7 derniers jours
STATUTS = ["À analyser", "À préparer", "Prêt", "Envoyé", "Entretien", "Refusé", "Accepté"]
STATUTS_FINAUX = ("Envoyé", "Entretien", "Refusé", "Accepté")
EMAIL_PAR_DEFAUT = "wessimrahali@gmail.com"
NOM_PROFIL = os.environ.get("PROFIL_NOM", "Wassim Rahali")

# ---------------- Profil : mot-clé -> poids (modifie librement) ----------------
PROFIL = {
    # 1. IA / GenAI / agents
    "llm": 12, "genai": 12, "generative": 10, "générative": 10, "agent": 9, "rag": 10,
    "intelligence artificielle": 9, "ia ": 6, "nlp": 8, "chatbot": 8, "mcp": 6, "langchain": 8,
    # 2. Data engineering
    "data engineering": 12, "big data": 10, "spark": 9, "airflow": 9, "dbt": 8, "etl": 8,
    "kafka": 8, "data warehouse": 8, "data lake": 8,
    # 3. Data science / ML
    "machine learning": 10, "data science": 10, "scikit": 6, "xgboost": 5, "deep learning": 8,
    "prédictive": 6, "predictive": 6,
    # 4. BI
    "business intelligence": 9, "power bi": 8, "tableau": 6, "dashboard": 5, "kpi": 4, "data analytics": 8,
    # 5. Cloud / DevOps / MLOps
    "mlops": 10, "mlflow": 6, "docker": 6, "kubernetes": 6, "devops": 7, "ci/cd": 5, "cloud": 4,
    "azure": 4, "aws": 4,
    # 6. ERP / CRM
    "erp": 4, "crm": 4, "odoo": 4, "sap": 2,
    # 7. Full stack
    "spring boot": 8, "angular": 7, "react": 6, "node": 5, "flutter": 5, "postgresql": 5,
    "python": 6, "flask": 4, "fastapi": 5, "sql": 3,
}
PENALITES = {"marketing": -12, "motion design": -20, "ressources humaines": -8, "comptab": -10,
             "finance": -4, "juridique": -15, "embarqué": -8, "electronique": -10, "électronique": -10}

# ---------------- Filtre domaine IT ----------------
IT_RE = re.compile(
    r"\b(informatique|logiciel|software|d[ée]velopp\w*|developer|full\s?stack|front\s?end|back\s?end|web|mobile|"
    r"application|api|data|donn[ée]es|big data|intelligence artificielle|ia|ai|ml|llm|rag|nlp|machine learning|"
    r"deep learning|cloud|devops|devsecops|mlops|docker|kubernetes|cyber\w*|s[ée]curit[ée] informatique|r[ée]seaux?|"
    r"erp|crm|sap|odoo|bi|power bi|python|java|javascript|angular|react|spring|node|flutter|sql|etl|iot|"
    r"blockchain|syst[èe]mes? d'information|plateformes?|automatisation|chatbots?|agents?|intelligents?)\b", re.I)
NON_IT_RE = re.compile(
    r"\b(marketing|communication|ressources humaines|rh|recrutement|comptab\w*|audit financier|finance|"
    r"juridique|droit|motion design|graphisme|commercial\w*|vente|g[ée]nie civil|m[ée]canique|"
    r"chimie|agroalimentaire|logistique|achats|qualit[ée]|infirmi\w*|pharmac\w*)\b", re.I)


def is_it(titre, texte):
    """Garde l'offre si le titre est IT, ou si le texte est clairement IT et le titre non hors-IT."""
    if IT_RE.search(titre or "") or re.search(r"\bIT\b", titre or ""):
        return True
    if NON_IT_RE.search(titre or ""):
        return False
    hits = {m.group(0).lower() for m in IT_RE.finditer(texte or "")}
    return len(hits) >= 3


def slug_hors_it(url):
    """Pré-filtre gratuit sur l'URL, avant de télécharger la page."""
    slug = url.rstrip("/").rsplit("/", 1)[-1].replace("-", " ")
    return bool(NON_IT_RE.search(slug)) and not IT_RE.search(slug)


def trop_ancienne(publie, jours=JOURS_MAX):
    """True si la date de publication est connue et plus vieille que `jours` jours."""
    if not publie:
        return False  # date inconnue : on garde l'offre
    try:
        d = datetime.fromisoformat(publie[:19])
    except ValueError:
        return False
    return d < datetime.now() - timedelta(days=jours)


# ---------------- Base PostgreSQL ----------------
def connect():
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("Variable d'environnement DATABASE_URL manquante.")
    return psycopg2.connect(url, connect_timeout=15)


def q(sql, params=None, fetch=True):
    """Exécute une requête (connexion courte). Retourne une liste de dicts si fetch=True."""
    con = connect()
    try:
        with con.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = [dict(r) for r in cur.fetchall()] if fetch and cur.description else []
        con.commit()
        return rows
    finally:
        con.close()


def qmany(sql, seq):
    con = connect()
    try:
        with con.cursor() as cur:
            psycopg2.extras.execute_batch(cur, sql, seq, page_size=200)
        con.commit()
    finally:
        con.close()


def init_db():
    q("""CREATE TABLE IF NOT EXISTS offers(
        url TEXT PRIMARY KEY, titre TEXT, entreprise TEXT, lieu TEXT, mode TEXT,
        duree TEXT, niveau TEXT, texte TEXT, email TEXT, portail TEXT, deadline TEXT,
        score INTEGER DEFAULT 0, matched TEXT, statut TEXT DEFAULT 'À analyser', notes TEXT DEFAULT '',
        collecte TEXT, objet TEXT DEFAULT '', date_envoi TEXT DEFAULT '', publie TEXT DEFAULT '')""", fetch=False)
    q("CREATE TABLE IF NOT EXISTS skipped(url TEXT PRIMARY KEY)", fetch=False)
    q("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)", fetch=False)
    q("CREATE TABLE IF NOT EXISTS files(key TEXT PRIMARY KEY, filename TEXT, data BYTEA)", fetch=False)
    q("CREATE INDEX IF NOT EXISTS idx_offers_score ON offers(score DESC)", fetch=False)


# ---------------- Config + CV (stockés en base : le disque Railway est éphémère) ----------------
def load_cfg():
    cfg = {"smtp_user": EMAIL_PAR_DEFAUT, "phone": ""}
    try:
        r = q("SELECT value FROM settings WHERE key='cfg'")
        if r:
            cfg.update({k: v for k, v in json.loads(r[0]["value"]).items() if v})
    except Exception:
        pass
    return cfg


def save_cfg(cfg):
    q("INSERT INTO settings(key,value) VALUES('cfg',%s) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value",
      (json.dumps(cfg, ensure_ascii=False),), fetch=False)


def save_cv(filename, data):
    q("INSERT INTO files(key,filename,data) VALUES('cv',%s,%s) "
      "ON CONFLICT (key) DO UPDATE SET filename=EXCLUDED.filename, data=EXCLUDED.data",
      (filename, psycopg2.Binary(data)), fetch=False)


def load_cv():
    r = q("SELECT filename, data FROM files WHERE key='cv'")
    return (r[0]["filename"], bytes(r[0]["data"])) if r else None


def cv_name():
    r = q("SELECT filename FROM files WHERE key='cv'")
    return r[0]["filename"] if r else None


# ---------------- Emails ----------------
def court(t, n=60):
    t = " ".join((t or "").split())
    return t if len(t) <= n else t[:n - 1].rstrip() + "…"


def objet_email(nom, offres):
    """Objet clair. Si l'entreprise impose un objet, on le reprend tel quel."""
    impose = next((o.get("objet") for o in offres if o.get("objet")), "")
    if impose:
        return impose
    if len(offres) == 1:
        return f"Candidature PFE 2026-2027 – {court(offres[0]['titre'], 60)} – {nom}"
    return f"Candidature PFE 2026-2027 – 2 sujets – {nom}"


def corps_email(nom, tel, offres):
    """Email court, rédigé au masculin."""
    if len(offres) == 1:
        sujet = (f"Votre sujet « {offres[0]['titre']} » m'intéresse particulièrement.\n\n"
                 f"Mon parcours en développement full stack, Data Science / Machine Learning et MLOps "
                 f"(projet SofFlexDesk) me permettrait de contribuer efficacement à ce projet.")
    else:
        liste = "\n".join(f"{i}. {o['titre']}" for i, o in enumerate(offres, 1))
        sujet = (f"Deux de vos sujets m'intéressent particulièrement :\n{liste}\n\n"
                 f"Mon parcours en développement full stack, Data Science / Machine Learning et MLOps "
                 f"(projet SofFlexDesk) me permettrait de contribuer efficacement à ces sujets.")
    lignes = ["Bonjour,", "",
              f"Je suis {nom}, étudiant en Master ISID (Ingénierie des Systèmes d'Information Décisionnels) "
              f"à l'ISET Zaghouan, à la recherche d'un PFE pour 2026-2027.",
              "", sujet, "",
              "Vous trouverez mon CV en pièce jointe. Je reste disponible pour un entretien.", "",
              "Cordialement,", nom]
    if tel:
        lignes.append(tel)
    return "\n".join(lignes)


def mailto_link(dest, sujet, corps):
    return f"mailto:{dest}?subject={urllib.parse.quote(sujet)}&body={urllib.parse.quote(corps)}"


# ---------------- Utilitaires ----------------
def decode_cf_email(hexstr):
    """Décode un email protégé par Cloudflare (cdn-cgi/l/email-protection#...)."""
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except Exception:
        return ""


EMAIL_RE = re.compile(r"^[\w.+-]+@[\w-]+(\.[\w-]+)+$")


def score_offre(texte):
    t = " " + texte.lower() + " "
    total, hits = 0, []
    for k, w in PROFIL.items():
        if k in t:
            total += w
            hits.append(k.strip())
    for k, w in PENALITES.items():
        if k in t:
            total += w
    return max(0, min(100, total)), ", ".join(hits[:12])


# ---------------- Collecte ----------------
class Collecteur:
    def __init__(self, log):
        self.log = log
        self.s = requests.Session()
        self.s.headers.update(UA)
        self.rp = urllib.robotparser.RobotFileParser()
        self.robots_status = None
        self.robots_txt = ""
        try:
            r = self.s.get(BASE + "/robots.txt", timeout=20)
            self.robots_status = r.status_code
            if r.status_code == 200:
                self.robots_txt = r.text
                self.rp.parse(r.text.splitlines())
                self.log("robots.txt lu (200) : collecte autorisée pour ce programme.")
            else:
                self.log(f"robots.txt : HTTP {r.status_code} (non lisible). "
                         "Par prudence, aucune collecte automatique.")
                self.rp.parse(["User-agent: *", "Disallow: /"])
        except Exception as ex:
            self.log(f"robots.txt inaccessible : {ex}")
            self.rp.parse(["User-agent: *", "Disallow: /"])

    def ok(self, url):
        try:
            return self.rp.can_fetch(UA["User-Agent"], url)
        except Exception:
            return True

    def get(self, url):
        if not self.ok(url):
            self.log(f"robots.txt interdit : {url}")
            return None
        time.sleep(DELAY)
        r = self.s.get(url, timeout=25)
        if r.status_code != 200:
            self.log(f"HTTP {r.status_code} pour {url}")
            return None
        return r.text

    OFFRE_RE = re.compile(rf"^{re.escape(BASE)}/stages/[^/?#]+/$")

    def _extraire_liens(self, html, base_url):
        soup = BeautifulSoup(html, "html.parser")
        out = []
        for a in soup.find_all("a", href=True):
            h = urllib.parse.urljoin(base_url, a["href"]).split("#")[0].split("?")[0]
            if self.OFFRE_RE.match(h) and "/page/" not in h and h not in out:
                out.append(h)
        return out

    def liens_sitemap(self, stop):
        """Plan B : sitemaps déclarés dans robots.txt."""
        sitemaps = re.findall(r"(?im)^sitemap:\s*(\S+)", self.robots_txt)
        if not sitemaps:
            sitemaps = [BASE + "/sitemap_index.xml", BASE + "/wp-sitemap.xml"]
        vus, file_, faits = [], list(sitemaps), set()
        while file_ and not stop.is_set() and len(faits) < 40:
            u = file_.pop(0)
            if u in faits:
                continue
            faits.add(u)
            xml = self.get(u)
            if not xml:
                continue
            for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml):
                if loc.endswith(".xml"):
                    file_.append(loc)
                elif self.OFFRE_RE.match(loc) and loc not in vus:
                    vus.append(loc)
            self.log(f"Sitemap {u.rsplit('/', 1)[-1]} : {len(vus)} offres cumulées")
        return vus

    CATEGORIES_IT = ["Informatique, IA & Données", "Systèmes, Réseaux & Cloud", "Web, Mobile & Design (UX/UI)"]

    def _lien_offre(self, h):
        h = h.split("#")[0].split("?")[0]
        return h if self.OFFRE_RE.match(h) and "/page/" not in h else None

    def _choisir_categorie(self, pg, cat):
        for sel in pg.query_selector_all("select"):
            try:
                sel.select_option(label=cat)
                pg.wait_for_timeout(2500)
                return True
            except Exception:
                continue
        try:  # liste déroulante personnalisée
            pg.get_by_text(re.compile("importe quelle cat", re.I)).first.click()
            pg.get_by_text(cat, exact=True).first.click()
            pg.wait_for_timeout(2500)
            return True
        except Exception:
            return False

    def liens_navigateur(self, max_clics, stop, it_only):
        """La liste /stages/ est chargée en JavaScript : on l'affiche avec un navigateur headless."""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.log("Playwright absent (pip install playwright && playwright install chromium).")
            return []
        vus = []
        cats = self.CATEGORIES_IT if it_only else [None]
        try:
            with sync_playwright() as pw:
                # --no-sandbox / --disable-dev-shm-usage : nécessaires dans un conteneur (Railway)
                br = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
                for cat in cats:
                    if stop.is_set():
                        break
                    pg = br.new_page(user_agent=UA["User-Agent"])
                    pg.goto(BASE + "/stages/", wait_until="domcontentloaded", timeout=60000)
                    pg.wait_for_timeout(2500)
                    label = cat or "toutes catégories"
                    if cat and not self._choisir_categorie(pg, cat):
                        self.log(f"Catégorie « {cat} » introuvable sur la page, ignorée.")
                        pg.close()
                        continue
                    stagn = 0
                    for i in range(max_clics + 1):
                        if stop.is_set():
                            break
                        hrefs = pg.eval_on_selector_all("a[href]", "els => els.map(e => e.href)")
                        nouveaux = 0
                        for h in hrefs:
                            l = self._lien_offre(h)
                            if l and l not in vus:
                                vus.append(l)
                                nouveaux += 1
                        self.log(f"[{label}] chargement {i} : {len(vus)} offres (+{nouveaux})")
                        stagn = stagn + 1 if nouveaux == 0 else 0
                        if stagn >= 2 or i == max_clics:
                            break
                        btn = pg.get_by_text(re.compile(r"Afficher plus", re.I))
                        if btn.count() == 0 or not btn.first.is_visible():
                            break
                        btn.first.click()
                        pg.wait_for_timeout(1500)
                    pg.close()
                br.close()
        except Exception as ex:
            self.log(f"Navigateur : {ex}")
        return vus

    def liens_offres(self, max_pages, stop, it_only=True):
        ordre = ("navigateur", "sitemap") if it_only else ("sitemap", "navigateur")
        if os.environ.get("USE_BROWSER", "1") == "0":  # hébergeur sans assez de RAM pour Chromium
            ordre = ("sitemap",)
        for methode in ordre:
            if stop.is_set():
                return []
            vus = (self.liens_navigateur(max_pages, stop, it_only) if methode == "navigateur"
                   else self.liens_sitemap(stop))
            if vus:
                self.log(f"{len(vus)} offres trouvées via {methode}")
                return vus
            self.log(f"Aucune offre via {methode}, méthode suivante…")
        vus = []  # dernier recours : HTML statique
        for p in range(1, 4):
            url = f"{BASE}/stages/" if p == 1 else f"{BASE}/stages/page/{p}/"
            html = self.get(url)
            if not html:
                break
            nouveaux = [h for h in self._extraire_liens(html, url) if h not in vus]
            vus += nouveaux
            if not nouveaux:
                break
        return vus

    def parse_offre(self, url):
        html = self.get(url)
        if not html:
            return None
        soup = BeautifulSoup(html, "html.parser")
        h1 = soup.find("h1")
        titre = h1.get_text(" ", strip=True) if h1 else url
        ent = soup.find("a", href=re.compile(r"/entreprises/[^/]+/?$"))
        entreprise = ent.get_text(" ", strip=True) if ent else ""
        publie = ""
        mp = soup.find("meta", attrs={"property": "article:published_time"})
        if mp and mp.get("content"):
            publie = mp["content"][:19]
        else:
            tm = soup.find("time", attrs={"datetime": True})
            if tm:
                publie = tm["datetime"][:19]
            else:
                mj = re.search(r'"datePublished"\s*:\s*"([^"]+)"', html)
                publie = mj.group(1)[:19] if mj else ""
        for tag in soup(["script", "style", "nav", "footer", "header"]):
            tag.decompose()
        texte = soup.get_text("\n", strip=True)
        # Bloc utile : à partir du titre jusqu'aux "autres sujets"
        i = texte.find("Le sujet")
        j = texte.find("Les autres sujets")
        corps = texte[i:j if j > i else None] if i >= 0 else texte
        corps = corps[:6000]

        emails = set()
        portail = ""
        for a in soup.find_all("a", href=True):
            m = re.search(r"email-protection#([0-9a-fA-F]+)", a["href"])
            if m:
                d = decode_cf_email(m.group(1))
                if EMAIL_RE.match(d):
                    emails.add(d)
            if a["href"].lower().startswith("mailto:"):
                d = urllib.parse.unquote(a["href"][7:].split("?")[0]).strip()
                if EMAIL_RE.match(d):
                    emails.add(d)
            if "postuler" in a.get_text(" ", strip=True).lower() and "pfebooks.com" not in a["href"] \
                    and a["href"].startswith("http") and not portail:
                portail = a["href"]
        for sp in soup.find_all(attrs={"data-cfemail": True}):
            d = decode_cf_email(sp["data-cfemail"])
            if EMAIL_RE.match(d):
                emails.add(d)
        for d in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", texte):
            if EMAIL_RE.match(d):
                emails.add(d)
        emails = {e for e in emails if not e.lower().endswith("@pfebooks.com")}

        def champ(pat):
            m = re.search(pat, corps, re.I)
            return m.group(1).strip() if m else ""

        lieu = champ(r"Lieu\s*:?\s*\n?([^\n]+)")
        duree = champ(r"Dur[ée]e\s*:?\s*\n?([^\n]+)")
        niveau = champ(r"Niveau\s*:?\s*\n?([^\n]+)")
        mode = next((m for m in ("Hybride", "Présentiel", "Télétravail", "Remote") if m.lower() in texte.lower()), "")
        dl = champ(r"(?:Date limite|Clôture)[^\d]{0,40}(\d{1,2}[/ ]\S+[/ ]\d{4})")
        mo_ = re.search(r"(?:en objet|objet\s+(?:du|de l['’]\s?)\s*(?:e-?mail|mail|message|courriel))"
                        r"[^:«\"“\n]{0,30}[:«\"“]\s*([^\n»\"”]{5,100})", texte, re.I)
        objet = mo_.group(1).strip() if mo_ else ""
        sc, matched = score_offre(titre + " " + corps)
        return dict(url=url, titre=titre, entreprise=entreprise, lieu=lieu, mode=mode,
                    duree=duree, niveau=niveau, texte=corps, email=", ".join(sorted(emails)),
                    portail=portail, deadline=dl, score=sc, matched=matched, objet=objet, publie=publie)


# ---------------- Tâches de fond (une seule à la fois, partagée entre sessions) ----------------
class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.name = ""
        self.stop = threading.Event()
        self.logs = collections.deque(maxlen=400)
        self.n, self.total, self.label, self.indeterminate = 0, 0, "", False

    def log(self, msg):
        self.logs.append(f"{time.strftime('%H:%M:%S')}  {msg}")

    def pset(self, n, total, label="offres analysées"):
        self.indeterminate = False
        self.n, self.total, self.label = n, total, label

    def start(self, name, target, *args):
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.name = name
            self.stop.clear()
            self.n, self.total, self.label, self.indeterminate = 0, 0, "", True

        def run():
            try:
                target(self, *args)
            except Exception as ex:
                self.log(f"Erreur ({name}) : {ex}")
            finally:
                self.indeterminate = False
                self.running = False

        threading.Thread(target=run, daemon=True).start()
        return True


JOB = Job()


def tache_collecte(job, maxp, it_only):
    col = Collecteur(job.log)
    liens = col.liens_offres(maxp, job.stop, it_only)
    deja = {r["url"] for r in q("SELECT url FROM offers")}
    ignorees = {r["url"] for r in q("SELECT url FROM skipped")}
    todo = [u for u in liens if u not in deja and u not in ignorees]
    if it_only:
        hors = {u for u in todo if slug_hors_it(u)}
        if hors:
            qmany("INSERT INTO skipped(url) VALUES (%s) ON CONFLICT DO NOTHING", [(u,) for u in hors])
        todo = [u for u in todo if u not in hors]
        job.log(f"Filtre IT : {len(hors)} offres hors IT écartées d'après leur titre")
    job.log(f"{len(liens)} offres trouvées, {len(todo)} à analyser "
            f"(seules les offres des {JOURS_MAX} derniers jours sont gardées)")
    job.pset(0, len(todo))
    anciennes = 0
    for n, u in enumerate(todo, 1):
        if job.stop.is_set():
            job.log("Arrêt demandé.")
            break
        job.pset(n, len(todo))
        try:
            d = col.parse_offre(u)
        except Exception as ex:
            job.log(f"Erreur {u} : {ex}")
            continue
        if d and trop_ancienne(d.get("publie")):
            anciennes += 1
            q("INSERT INTO skipped(url) VALUES (%s) ON CONFLICT DO NOTHING", (u,), fetch=False)
            continue
        if d and it_only and not is_it(d["titre"], d["texte"]):
            q("INSERT INTO skipped(url) VALUES (%s) ON CONFLICT DO NOTHING", (u,), fetch=False)
            continue
        if d:
            d["collecte"] = time.strftime("%Y-%m-%d %H:%M")
            q("""INSERT INTO offers
                (url,titre,entreprise,lieu,mode,duree,niveau,texte,email,portail,deadline,score,matched,collecte,objet,publie)
                VALUES (%(url)s,%(titre)s,%(entreprise)s,%(lieu)s,%(mode)s,%(duree)s,%(niveau)s,%(texte)s,%(email)s,
                %(portail)s,%(deadline)s,%(score)s,%(matched)s,%(collecte)s,%(objet)s,%(publie)s)
                ON CONFLICT (url) DO NOTHING""", d, fetch=False)
        if n % 10 == 0:
            job.log(f"  {n}/{len(todo)} analysées")
    job.log(f"{anciennes} offres de plus de {JOURS_MAX} jours ignorées.")
    job.log("Collecte terminée.")


def tache_reparer(job):
    urls = [r["url"] for r in q(
        "SELECT url FROM offers WHERE (email IS NULL OR email='') "
        "AND statut NOT IN ('Envoyé','Entretien','Refusé','Accepté') ORDER BY score DESC")]
    col = Collecteur(job.log)
    job.log(f"Réparation : {len(urls)} offres sans email à relire")
    job.pset(0, len(urls))
    trouves = 0
    for n, u in enumerate(urls, 1):
        if job.stop.is_set():
            job.log("Arrêt demandé.")
            break
        job.pset(n, len(urls))
        try:
            d = col.parse_offre(u)
        except Exception as ex:
            job.log(f"Erreur {u} : {ex}")
            continue
        if d and d["email"]:
            trouves += 1
            q("UPDATE offers SET email=%s, portail=%s WHERE url=%s", (d["email"], d["portail"], u), fetch=False)
    job.log(f"Réparation terminée : {trouves} email(s) retrouvé(s).")


def tache_envoi(job, selection, smtp_user, pwd, nom, cv):
    """selection : liste de dict(dest, entreprise, offres, objet, corps). cv : (filename, bytes)."""
    envoyes = 0
    srv = None

    def connecter():
        s = smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=60)
        s.login(smtp_user, pwd)
        return s

    try:
        job.log("Connexion à Gmail…")
        try:
            srv = connecter()
        except smtplib.SMTPAuthenticationError:
            job.log("✗ Gmail a refusé le mot de passe : il faut un mot de passe d'APPLICATION "
                    "(compte Google → Sécurité → Validation en 2 étapes → Mots de passe des applications).")
            return
        nomcv, data = cv
        maintype, subtype = (mimetypes.guess_type(nomcv)[0] or "application/octet-stream").split("/", 1)
        total = len(selection)
        job.pset(0, total, "emails envoyés")
        for n, p_ in enumerate(selection, 1):
            if job.stop.is_set():
                job.log("Arrêt demandé.")
                break
            msg = EmailMessage()
            msg["From"] = formataddr((nom, smtp_user))
            msg["To"] = p_["dest"]
            msg["Subject"] = p_["objet"]
            msg.set_content(p_["corps"])
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=nomcv)
            try:
                try:
                    srv.send_message(msg)
                except smtplib.SMTPServerDisconnected:
                    srv = connecter()
                    srv.send_message(msg)
            except Exception as ex:
                job.log(f"✗ {p_['entreprise']} ({p_['dest']}) : {ex}")
                continue
            envoyes += 1
            now = time.strftime("%Y-%m-%d %H:%M")
            for o in p_["offres"]:
                q("UPDATE offers SET statut='Envoyé', date_envoi=%s WHERE url=%s", (now, o["url"]), fetch=False)
            job.log(f"✓ {p_['entreprise']} → {p_['dest']}")
            job.pset(n, total, "emails envoyés")
            for _ in range(random.randint(4, 7)):  # pause entre deux envois
                if job.stop.is_set():
                    break
                time.sleep(1)
        job.log(f"Envoi terminé : {envoyes} email(s) envoyé(s).")
    finally:
        try:
            if srv:
                srv.quit()
        except Exception:
            pass


# ---------------- Requêtes pour l'interface ----------------
def fetch_offers(smin=0, search="", statut="Tous", recent=False, it_only=True):
    sql = ("SELECT url,score,entreprise,titre,mode,lieu,email,portail,deadline,statut,texte,publie,collecte "
           "FROM offers WHERE score>=%s")
    p = [smin]
    if search.strip():
        sql += " AND (titre ILIKE %s OR entreprise ILIKE %s OR texte ILIKE %s)"
        s = f"%{search.strip()}%"
        p += [s, s, s]
    if statut != "Tous":
        sql += " AND statut=%s"
        p.append(statut)
    sql += (" ORDER BY COALESCE(NULLIF(publie,''), collecte) DESC, score DESC" if recent
            else " ORDER BY score DESC")
    rows = q(sql, p)
    if it_only:
        rows = [r for r in rows if is_it(r["titre"], r["texte"])]
    return rows


def get_offer(url):
    r = q("SELECT * FROM offers WHERE url=%s", (url,))
    return r[0] if r else None


def set_statut(url, statut):
    q("UPDATE offers SET statut=%s WHERE url=%s", (statut, url), fetch=False)


def rescore():
    rows = q("SELECT url,titre,texte FROM offers")
    data = []
    for r in rows:
        sc, m = score_offre((r["titre"] or "") + " " + (r["texte"] or ""))
        data.append((sc, m, r["url"]))
    qmany("UPDATE offers SET score=%s, matched=%s WHERE url=%s", data)
    return len(data)


def counts():
    r = q("SELECT COUNT(*) AS tot, COUNT(*) FILTER (WHERE email IS NOT NULL AND email<>'') AS avec FROM offers")
    return r[0]["tot"], r[0]["avec"]


def export_rows():
    return q("SELECT score,entreprise,titre,mode,lieu,duree,niveau,email,portail,deadline,statut,date_envoi,url "
             "FROM offers ORDER BY score DESC")


def planifier(smin, recent, phone):
    """1 email par entreprise (email uniquement), 2 sujets IT maximum, meilleurs scores."""
    rows = q("SELECT * FROM offers WHERE email IS NOT NULL AND email <> '' AND score >= %s", (smin,))
    contactes = {(r["email"] or "").split(",")[0].strip().lower() for r in rows if r["statut"] in STATUTS_FINAUX}
    groupes = {}
    for r in rows:
        dest = (r["email"] or "").split(",")[0].strip()
        if not dest or r["statut"] in STATUTS_FINAUX or dest.lower() in contactes:
            continue
        if not is_it(r["titre"], r["texte"]):
            continue
        groupes.setdefault(dest, []).append(r)

    def cle(r):
        if recent:
            return (r.get("publie") or r.get("collecte") or "", r["score"] or 0)
        return (r["score"] or 0, "")

    plan = []
    for dest, lst in groupes.items():
        lst.sort(key=cle, reverse=True)
        choix = lst[:2]
        plan.append(dict(dest=dest, entreprise=choix[0]["entreprise"], offres=choix,
                         objet=objet_email(NOM_PROFIL, choix), corps=corps_email(NOM_PROFIL, phone, choix)))
    plan.sort(key=lambda p: cle(p["offres"][0]), reverse=True)
    return plan

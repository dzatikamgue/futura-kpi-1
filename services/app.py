"""Futura Services généraux — personnel (visas, cartes de séjour, billets d'avion) et logements
(loyers, électricité, eau, réparations).

Module du portail Futura (connexion unique /sso). Les gestionnaires (RH / services généraux) saisissent,
la direction consulte, l'occupant d'un logement y signale les réparations.

Lancement local :  flask --app app run --debug
Production      :  gunicorn "app:create_app()"
"""
import io
import os
import re
import secrets as _secrets
import time
from collections import defaultdict
from datetime import date, timedelta
from functools import wraps

import click
from flask import (Flask, abort, flash, has_request_context, redirect, render_template, request,
                   send_file, session, url_for)
from flask_login import LoginManager, current_user, login_required, login_user, logout_user
from flask_wtf.csrf import CSRFError, CSRFProtect
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from werkzeug.middleware.proxy_fix import ProxyFix

import formulaires as F
from models import (MODES_PAIEMENT, ALERTE_BAIL_JOURS, ALERTE_DOC_JOURS, CATEGORIES_REPARATION, FOURNISSEURS, MIMES_AUTORISES,
                    MOTIFS_BILLET, OBJETS_PIECE, PERIODICITES, RENOUVELLEMENT, REPARATIONS_OUVERTES, ROLES,
                    STATUTS_BILLET, TYPES_DEPENSE_VOYAGE, STATUTS_REPARATION, TYPES_DOCUMENT, TYPES_ENERGIE, UNITES, URGENCES,
                    TYPES_ENTREPRISE, Billet, Document, Entreprise, FactureEnergie, Journal, Logement, Loyer, Parametre, Personne, Piece,
                    Reparation, SuiviReparation, User, aujourdhui, db, migrer, mois_ajoutes, now)

csrf = CSRFProtect()
login_manager = LoginManager()
PAR_PAGE = 30
TAILLE_MAX_PIECE = 10 * 1024 * 1024
NB_MAX_PIECES = 6
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
        "novembre", "décembre"]
MOIS_COURTS = ["janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc."]

# Sous-modules affichés à l'accueil (code, titre, icône, couleur, famille)
SOUS_MODULES = {
    "documents": dict(titre="Visas et cartes de séjour", icone="id", famille="Personnel",
                      description="Visa et carte de séjour en cours de chaque personne : début, fin, alerte 30 jours "
                                  "avant l'expiration et suivi du renouvellement."),
    "billets": dict(titre="Billets d'avion", icone="plane", famille="Personnel",
                    description="Billets des employés : congés, missions, prises de poste et coûts."),
    "loyers": dict(titre="Loyers", icone="key", famille="Logements",
                   description="Échéances de loyer par logement : payées, à venir, en retard."),
    "electricite": dict(titre="Électricité", icone="bolt", famille="Logements",
                        description="Factures ENEO par logement : consommation, montants, paiements."),
    "eau": dict(titre="Eau", icone="drop", famille="Logements",
                description="Factures CAMWATER par logement : consommation, montants, paiements."),
    "reparations": dict(titre="Réparations", icone="wrench", famille="Logements",
                        description="Pannes signalées par les occupants, suivi des travaux et coûts."),
}


# --------------------------------------------------------------------------- #
#  Application
# --------------------------------------------------------------------------- #

def create_app():
    app = Flask(__name__, instance_relative_config=True)
    os.makedirs(app.instance_path, exist_ok=True)

    prod = bool(os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("PRODUCTION"))
    secret = os.environ.get("SECRET_KEY")
    if not secret:
        if prod:
            raise RuntimeError("Variable d'environnement SECRET_KEY manquante.")
        secret = "dev-uniquement-ne-jamais-utiliser-en-production"

    db_url = os.environ.get("DATABASE_URL") or "sqlite:///" + os.path.join(app.instance_path, "services.db")
    for prefixe in ("postgres://", "postgresql://"):
        if db_url.startswith(prefixe):
            db_url = "postgresql+psycopg://" + db_url[len(prefixe):]
            break

    app.config.update(
        SECRET_KEY=secret,
        SQLALCHEMY_DATABASE_URI=db_url,
        SQLALCHEMY_ENGINE_OPTIONS={"pool_pre_ping": True},
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=prod,
        REMEMBER_COOKIE_SECURE=prod,
        REMEMBER_COOKIE_HTTPONLY=True,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        WTF_CSRF_TIME_LIMIT=None,
        MAX_CONTENT_LENGTH=NB_MAX_PIECES * TAILLE_MAX_PIECE + 1024 * 1024,
    )
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    db.init_app(app)
    csrf.init_app(app)
    login_manager.init_app(app)
    login_manager.login_view = "login"
    login_manager.login_message = "Veuillez vous connecter pour accéder à cette page."
    login_manager.login_message_category = "info"

    with app.app_context():
        try:
            migrer()
            bootstrap_admin()
        except IntegrityError:
            db.session.rollback()
        try:                       # un import défaillant ne doit jamais empêcher l'application de démarrer
            import_initial()
        except Exception as e:
            db.session.rollback()
            print(f"Import initial : échec, rien n'est importé ({type(e).__name__}: {str(e)[:300]})", flush=True)
        try:
            purger_logements_importes()
        except Exception as e:
            db.session.rollback()
            print(f"Purge logements importés : échec, rien n'est supprimé ({type(e).__name__}: {str(e)[:300]})", flush=True)

    register_filters(app)
    register_routes(app)
    register_cli(app)
    return app


@login_manager.user_loader
def load_user(uid):
    return db.session.get(User, int(uid))


def bootstrap_admin():
    email, mdp = os.environ.get("ADMIN_EMAIL"), os.environ.get("ADMIN_PASSWORD")
    if email and mdp and not User.query.first():
        u = User(nom=os.environ.get("ADMIN_NOM", "Administrateur"), email=email.lower().strip(), role="admin")
        u.set_password(mdp)
        db.session.add(u)
        db.session.commit()


# --------------------------------------------------------------------------- #
#  Utilitaires
# --------------------------------------------------------------------------- #

def roles(*autorises):
    def deco(f):
        @wraps(f)
        @login_required
        def wrapper(*a, **k):
            if current_user.role not in autorises:
                abort(403)
            return f(*a, **k)
        return wrapper
    return deco


gestion = roles("admin", "gestionnaire")
lecture = roles("admin", "gestionnaire", "direction")


def journaliser(action, cible="", details=""):
    connecte = has_request_context() and current_user and current_user.is_authenticated
    db.session.add(Journal(user_id=current_user.id if connecte else None, action=action,
                           cible=(cible or "")[:160], details=details))


def parametre(cle, defaut):
    p = db.session.get(Parametre, cle)
    try:
        return int(p.valeur) if p else defaut
    except ValueError:
        return defaut


def seuil_docs():
    return parametre("alerte_documents_jours", ALERTE_DOC_JOURS)


def seuil_bail():
    return parametre("alerte_bail_jours", ALERTE_BAIL_JOURS)


def ou_404(modele, oid):
    return db.session.get(modele, oid) or abort(404)


def options_personnes():
    return [(p.id, p.nom + (f" · {p.entreprise_nom}" if p.entreprise_nom else ""))
            for p in Personne.query.options(selectinload(Personne.entreprise)).filter_by(actif=True).order_by(Personne.nom)]


def options_entreprises(toutes=False):
    q = Entreprise.query if toutes else Entreprise.query.filter_by(actif=True)
    return [(e.id, e.nom + (" (externe)" if e.externe else "")) for e in q.order_by(Entreprise.type_entreprise.desc(), Entreprise.nom)]


def url_portail_api():
    """Adresse de l'API du portail (PORTAIL_API_URL, sinon déduite de PORTAIL_URL)."""
    u = (os.environ.get("PORTAIL_API_URL") or "").strip().rstrip("/")
    if not u:
        u = (os.environ.get("PORTAIL_URL") or "").strip().rstrip("/")
        if u.endswith("/modules"):
            u = u[: -len("/modules")]
    return u or None


def chercher_annuaire(q):
    """Cherche une personne dans l'annuaire commun du portail (personnel KPI + comptes des autres modules).

    Retourne (liste, erreur). Demande signée avec le secret partagé (SSO_SECRET).
    """
    import hashlib
    import hmac
    import json
    import urllib.request
    base, secret = url_portail_api(), os.environ.get("SSO_SECRET")
    if not base or not secret:
        return [], "L'annuaire du portail n'est pas configuré : saisissez la personne à la main."
    corps = json.dumps({"q": q}).encode()
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode(), ts.encode() + b"." + corps, hashlib.sha256).hexdigest()
    req = urllib.request.Request(f"{base}/modules/api/annuaire", data=corps, method="POST", headers={
        "Content-Type": "application/json", "X-Futura-Module": "services", "X-Futura-Horodatage": ts,
        "X-Futura-Signature": sig})
    try:
        with urllib.request.urlopen(req, timeout=6) as r:
            return json.loads(r.read().decode("utf-8")).get("personnes") or [], None
    except Exception:
        return [], "Le portail ne répond pas pour le moment : réessayez, ou saisissez la personne à la main."


def importer_lignes(lignes, ent, user_id=None, choisies=None):
    """Enregistre des lignes analysées par import_excel (personnes + visas / cartes). Retourne (nb_p, nb_d, ignorées)."""
    import import_excel as IX
    pers = {IX.cle_nom(p.nom): p for p in Personne.query.options(selectinload(Personne.documents))}
    nb_p, nb_d, ignores = 0, 0, 0
    for l in lignes:
        if not isinstance(l, dict) or (choisies is not None and f"{l.get('feuille')}:{l.get('ligne')}" not in choisies):
            continue
        t, nom = l.get("type_doc"), str(l.get("nom") or "").strip()[:160]
        try:
            exp = date.fromisoformat(l.get("expiration") or "")
        except ValueError:
            exp = None
        if t not in TYPES_DOCUMENT or not nom or not exp or l.get("probleme"):
            ignores += 1
            continue
        p = pers.get(IX.cle_nom(nom))
        if not p:
            p = Personne(nom=nom, entreprise=ent, cree_par_id=user_id)
            db.session.add(p)
            db.session.flush()
            pers[IX.cle_nom(nom)] = p
            nb_p += 1
        if not p.entreprise_id:
            p.entreprise = ent
        if not p.nationalite and l.get("nationalite"):
            p.nationalite = str(l["nationalite"])[:80]
        if any(d.type_doc == t and d.date_expiration == exp for d in p.documents):
            ignores += 1
            continue
        d = Document(personne=p, type_doc=t, date_expiration=exp, categorie=(str(l.get("categorie") or "")[:120] or None),
                     renouvellement_note=(str(l.get("note") or "")[:255] or None), renouvellement="", cree_par_id=user_id)
        db.session.add(d)
        db.session.flush()
        for a in p.documents:          # le plus récent du même type remplace l'ancien
            if a.id != d.id and a.type_doc == t and not a.remplace and a.date_expiration < exp:
                a.remplace = True
        if any(a.id != d.id and a.type_doc == t and not a.remplace and a.date_expiration > exp for a in p.documents):
            d.remplace = True
        nb_d += 1
    return nb_p, nb_d, ignores


def purger_logements_importes():
    """Suppression ponctuelle des logements importés depuis les fichiers (variable PURGE_LOGEMENTS_IMPORTES=1).

    Une sauvegarde complète (logements + paiements) est gardée dans les paramètres et téléchargeable
    en Excel par l'administrateur. Sont conservés : les logements créés à la main dans l'application
    (journal « Logement créé ») et ceux qui ont des factures ou des réparations.
    """
    import json
    if (os.environ.get("PURGE_LOGEMENTS_IMPORTES") or "").strip() != "1" or db.session.get(Parametre, "purge_logements_faite"):
        return
    manuels = {j.cible for j in Journal.query.filter_by(action="Logement créé")}
    sauvegarde, gardes, nb_loyers = [], [], 0
    for l in Logement.query.order_by(Logement.batiment, Logement.numero).all():
        if l.nom in manuels or l.factures or l.reparations:
            gardes.append(l.nom)
            continue
        d = {c.name: getattr(l, c.name) for c in Logement.__table__.columns}
        d["paiements"] = [{c.name: getattr(x, c.name) for c in Loyer.__table__.columns} for x in l.loyers]
        sauvegarde.append(d)
        nb_loyers += len(l.loyers)
        for x in l.loyers:
            supprimer_pieces("loyer", x.id)
        supprimer_pieces("logement", l.id)
        for p in l.occupants:
            p.logement_id = None
        User.query.filter_by(logement_id=l.id).update({"logement_id": None})
        db.session.delete(l)
    db.session.add(Parametre(cle="sauvegarde_logements_importes",
                             valeur=json.dumps(sauvegarde, default=str, ensure_ascii=False)))
    db.session.add(Parametre(cle="purge_logements_faite", valeur=now().isoformat()))
    journaliser("Logements importés supprimés", "", f"{len(sauvegarde)} logement(s), {nb_loyers} paiement(s) — sauvegarde conservée")
    db.session.commit()
    print(f"Purge : {len(sauvegarde)} logement(s) et {nb_loyers} paiement(s) supprimés ; {len(gardes)} conservé(s).", flush=True)


def cle_nom(nom):
    """Clé de rapprochement d'un nom : mots en majuscules, sans accents ni « épouse », dans n'importe quel ordre."""
    import unicodedata
    s = unicodedata.normalize("NFKD", nom or "").encode("ascii", "ignore").decode().upper()
    mots = re.sub(r"[^A-Z ]", " ", s).split()
    return " ".join(sorted(m for m in mots if m not in ("EPSE", "EP", "MR", "MME", "MRS", "ET", "AND")))


def importer_billets(lignes):
    """Billets / frais de voyage d'un suivi d'agence. Voyageur rapproché du personnel par son nom, créé sinon.

    Une ligne déjà présente (même voyageur, même référence agence, même montant) n'est pas recréée.
    """
    if not lignes:
        return
    personnes = {cle_nom(p.nom): p for p in Personne.query.all()}
    nb, nb_p, deja = 0, 0, 0
    for x in lignes:
        nom = re.sub(r"\s+", " ", str(x.get("passager") or "")).strip()
        if not nom or not x.get("date"):
            continue
        cle = cle_nom(nom)
        p = personnes.get(cle)
        if p is None:
            p = Personne(nom=nom, actif=True, notes="Créé à l'import du suivi des billets d'avion.")
            db.session.add(p)
            db.session.flush()
            personnes[cle] = p
            nb_p += 1
        if Billet.query.filter_by(personne_id=p.id, reservation=x.get("reference"), montant=x.get("montant"),
                                  date_depart=date.fromisoformat(x["date"])).first():
            deja += 1
            continue
        db.session.add(Billet(
            personne_id=p.id, motif=x.get("motif") or "autre", type_depense=x.get("type") or "billet",
            depart=(x.get("depart") or "—")[:80], arrivee=(x.get("arrivee") or "—")[:80],
            date_depart=date.fromisoformat(x["date"]), compagnie=(x.get("compagnie") or None),
            reservation=(x.get("reference") or None), agence=x.get("agence"), bon_od=x.get("bon_od"),
            paye=x.get("paye"), montant=x.get("montant"), statut="emis", notes=x.get("notes")))
        nb += 1
    db.session.commit()
    print(f"Import billets : {nb} ligne(s) créée(s), {deja} déjà présente(s), {nb_p} voyageur(s) ajouté(s) au personnel.", flush=True)


def import_initial():
    """Import ponctuel transmis par la variable d'environnement IMPORT_VISAS (JSON en base64, jamais dans le code).

    Format : {"entreprise": "Futura", "lignes": [...]} (lignes d'import_excel). Rejouable sans doublon.
    """
    import base64
    import hashlib
    import json
    brut = (os.environ.get("IMPORT_VISAS") or "").strip()
    if not brut:
        return
    empreinte = hashlib.sha256(brut.encode()).hexdigest()[:16]
    if (db.session.get(Parametre, "import_visas_fait") or Parametre(valeur="")).valeur == empreinte:
        return
    try:
        if brut.startswith("z:"):          # JSON compressé (zlib) puis base64
            import zlib
            donnees = json.loads(zlib.decompress(base64.b64decode(brut[2:])).decode("utf-8"))
        else:
            donnees = json.loads(base64.b64decode(brut).decode("utf-8"))
    except Exception:
        print("Import initial : variable IMPORT_VISAS illisible, rien n'est importé.", flush=True)
        return
    importer_billets(donnees.get("billets") or [])
    # Logements (bâtiment + n° d'appartement) : créés s'ils n'existent pas encore
    nb_l = 0
    champs_l = ("batiment", "numero", "residents", "mode_paiement", "type_logement", "ville", "loyer", "charges",
                "charges_mode", "periodicite", "caution", "notes", "quartier", "bailleur", "montant_periode", "actif")
    dates_l = ("bail_debut", "bail_fin", "date_entree")
    nb_maj = 0
    for x in donnees.get("logements") or []:
        bat, num = str(x.get("batiment") or "").strip(), str(x.get("numero") or "").strip()
        nom = (x.get("nom_cle") or f"{bat} — {num or x.get('residents') or ''}").strip(" —")[:120]
        if not bat:
            continue
        q = Logement.query.filter(func.lower(Logement.batiment) == bat.lower())
        if num and donnees.get("cle_residents"):          # même bâtiment + même n° : les résidents départagent
            q = q.filter(Logement.residents == x.get("residents"))
        l = (q.filter(func.lower(Logement.numero) == num.lower()) if num else q.filter(Logement.nom == nom)).first()
        if l is None and donnees.get("maj_seulement"):     # mise à jour seule : on ne crée jamais
            print(f"Import : logement introuvable, ignoré ({nom[:60]})", flush=True)
            continue
        if l is None:
            l = Logement(nom=nom)
            db.session.add(l)
            nb_l += 1
        else:
            if not donnees.get("maj"):
                continue
            nb_maj += 1
        for k in champs_l:
            if k in x:
                setattr(l, k, x[k])
        for k in dates_l:
            if k in x:
                setattr(l, k, date.fromisoformat(x[k]) if x[k] else None)
        l.periodicite = l.periodicite or 1
        l.charges_mode = l.charges_mode or "aucune"
    if nb_maj:
        journaliser("Mise à jour logements (import)", "", f"{nb_maj} logement(s)")
        print(f"Import initial : {nb_maj} logement(s) mis à jour.", flush=True)
    if nb_l:
        journaliser("Import initial logements", "", f"{nb_l} logement(s)")
        print(f"Import initial : {nb_l} logement(s).", flush=True)
    if not donnees.get("lignes"):
        p = db.session.get(Parametre, "import_visas_fait") or Parametre(cle="import_visas_fait", valeur="")
        p.valeur = empreinte
        db.session.add(p)
        db.session.commit()
        return
    nom_ent = str(donnees.get("entreprise") or "Futura").strip()[:160]
    ent = next((e for e in Entreprise.query if e.nom.strip().lower().startswith(nom_ent.lower())), None)
    if not ent:
        ent = Entreprise(nom=nom_ent, type_entreprise="groupe")
        db.session.add(ent)
        db.session.flush()
    nb_p, nb_d, ign = importer_lignes(donnees.get("lignes") or [], ent)
    p = db.session.get(Parametre, "import_visas_fait") or Parametre(cle="import_visas_fait", valeur="")
    p.valeur = empreinte
    db.session.add(p)
    journaliser("Import initial visas / cartes de séjour", ent.nom,
                f"{nb_p} personne(s), {nb_d} document(s), {ign} ligne(s) ignorée(s)")
    db.session.commit()
    print(f"Import initial ({ent.nom}) : {nb_p} personne(s), {nb_d} document(s), {ign} ignorée(s).", flush=True)


def filtre_entreprise():
    """Entreprise choisie dans les filtres (?entreprise=<id>), ou None."""
    v = request.args.get("entreprise") or ""
    return db.session.get(Entreprise, int(v)) if v.isdigit() else None


def options_logements(tous=False):
    q = Logement.query if tous else Logement.query.filter_by(actif=True)
    return [(l.id, l.libelle) for l in q.order_by(Logement.nom)]


def type_reel(contenu):
    if contenu[:5] == b"%PDF-":
        return "application/pdf"
    if contenu[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if contenu[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if contenu[:4] == b"RIFF" and contenu[8:12] == b"WEBP":
        return "image/webp"
    return None


def lire_pieces(champ="pieces"):
    """Fichiers envoyés, contrôlés par leur contenu. Retourne (liste de Piece sans objet, erreur)."""
    fichiers = [x for x in request.files.getlist(champ) if x and x.filename]
    if len(fichiers) > NB_MAX_PIECES:
        return [], f"{NB_MAX_PIECES} fichiers maximum par envoi."
    pieces = []
    for fx in fichiers:
        contenu = fx.read()
        if not contenu:
            return [], f"« {fx.filename} » est vide."
        if len(contenu) > TAILLE_MAX_PIECE:
            return [], f"« {fx.filename} » dépasse 10 Mo. Réduisez la qualité du scan ou de la photo."
        mime = type_reel(contenu)
        if not mime:
            return [], f"« {fx.filename} » n'est ni un PDF ni une image (JPG, PNG, WEBP)."
        nom = re.sub(r"[^\w.\- ()]", "_", os.path.basename(fx.filename))[:200] or f"piece.{MIMES_AUTORISES[mime]}"
        pieces.append(Piece(nom_fichier=nom, mime=mime, taille=len(contenu), contenu=contenu,
                            ajoute_par_id=current_user.id))
    return pieces, None


def rattacher(pieces, objet, oid):
    for p in pieces:
        p.objet, p.objet_id = objet, oid
        db.session.add(p)


def pieces_de(objet, oid):
    return Piece.query.filter_by(objet=objet, objet_id=oid).order_by(Piece.ajoute_le).all()


def supprimer_pieces(objet, oid):
    Piece.query.filter_by(objet=objet, objet_id=oid).delete(synchronize_session=False)


def _milliers(n):
    return f"{int(n):,}".replace(",", " ")


def mois_libelle(d, court=False):
    if not d:
        return "—"
    return f"{(MOIS_COURTS if court else MOIS)[d.month - 1]} {d.year}"


def periode_libelle(debut, nb_mois):
    if not nb_mois or nb_mois == 1:
        return mois_libelle(debut)
    fin = mois_ajoutes(debut, nb_mois - 1)
    return f"{mois_libelle(debut, True)} → {mois_libelle(fin, True)}"


def args_page():
    try:
        return max(1, int(request.args.get("page", 1)))
    except ValueError:
        return 1


def recherche():
    return (request.args.get("q") or "").strip()


def exporter_excel(nom, titre, entetes, lignes, formats=None, largeurs=None, total_col=None):
    """Classeur Excel propre : titre, en-têtes au bleu Futura, filtres, volets figés, total."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    ws = wb.active
    ws.title = titre[:31]
    ws.append([f"Futura — {titre}"])
    ws["A1"].font = Font(bold=True, size=14, color="1F3F7F")
    ws.append([f"Export du {now():%d/%m/%Y à %H:%M} par {current_user.nom}"])
    ws["A2"].font = Font(italic=True, color="5B6370")
    ws.append(entetes)
    for c in ws[3]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F3F7F")
        c.alignment = Alignment(vertical="center", wrap_text=True)
    for l in lignes:
        ws.append(list(l))
    derniere = ws.max_row
    if total_col is not None and lignes:
        lettre = get_column_letter(total_col + 1)
        ligne = ["TOTAL"] + [""] * (len(entetes) - 1)
        ligne[total_col] = f"=SUM({lettre}4:{lettre}{derniere})"
        ws.append(ligne)
        for c in ws[ws.max_row]:
            c.font = Font(bold=True)
    formats = formats or {}
    for row in ws.iter_rows(min_row=4, max_row=ws.max_row):
        for i, fmt in formats.items():
            row[i].number_format = {"fcfa": '#,##0 "FCFA"', "date": "DD/MM/YYYY", "dateheure": "DD/MM/YYYY HH:MM",
                                    "nombre": "#,##0"}.get(fmt, fmt)
    for i, larg in enumerate(largeurs or [18] * len(entetes), 1):
        ws.column_dimensions[get_column_letter(i)].width = larg
    ws.freeze_panes = "B4"
    ws.auto_filter.ref = f"A3:{get_column_letter(len(entetes))}{max(derniere, 3)}"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    journaliser("Export Excel", titre, f"{len(lignes)} ligne(s)")
    db.session.commit()
    return send_file(buf, as_attachment=True, download_name=f"{nom}_{now():%Y%m%d_%H%M}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# --------------------------------------------------------------------------- #
#  Calculs : documents, loyers, factures, réparations
# --------------------------------------------------------------------------- #

def documents_en_vigueur(type_doc=None):
    q = Document.query.options(selectinload(Document.personne)).join(Personne) \
        .filter(Document.remplace.is_(False), Personne.actif.is_(True))
    if type_doc:
        q = q.filter(Document.type_doc == type_doc)
    return q


def stats_documents(type_doc, entreprise=None):
    s = seuil_docs()
    q = documents_en_vigueur(type_doc)
    if entreprise is not None:
        q = q.filter(Personne.entreprise_id == entreprise.id)
    docs = q.all()
    niv = [d.niveau(s) for d in docs]
    return dict(total=len(docs), valides=niv.count("ok"), alerte=niv.count("alerte") + niv.count("critique"),
                expires=niv.count("expire"))


def barre_entreprises():
    """Pour la barre des entreprises : personnel suivi et documents à renouveler par entreprise."""
    s = seuil_docs()
    nb_pers = dict(db.session.query(Personne.entreprise_id, func.count(Personne.id))
                   .filter(Personne.actif.is_(True)).group_by(Personne.entreprise_id).all())
    alertes = defaultdict(int)
    for d in documents_en_vigueur().filter(Document.date_expiration <= aujourdhui() + timedelta(days=s)):
        alertes[d.personne.entreprise_id] += 1
    return [dict(e=e, personnes=nb_pers.get(e.id, 0), alertes=alertes.get(e.id, 0))
            for e in Entreprise.query.filter_by(actif=True).order_by(Entreprise.type_entreprise.desc(), Entreprise.nom)]


def loyers_a_renouveler():
    """Logements loués dont la période payée se termine dans le délai de notification (ou est dépassée)."""
    s = seuil_bail()
    res = [l for l in Logement.query.filter(Logement.actif.is_(True))
           if l.jours_avant_fin is not None and l.jours_avant_fin <= s]
    return sorted(res, key=lambda l: l.fin_payee)


def loyers_dus(jusqu_au=None):
    """Toutes les échéances de loyer échues et non payées : liste de dict, plus ancienne d'abord."""
    res = []
    for l in Logement.query.options(selectinload(Logement.loyers)).filter_by(actif=True):
        for debut, limite in l.echeances_dues(jusqu_au):
            res.append(dict(logement=l, debut=debut, limite=limite, montant=l.montant_echeance,
                            jours=(aujourdhui() - limite).days, periode=periode_libelle(debut, l.periodicite)))
    return sorted(res, key=lambda x: x["limite"])


def loyers_a_venir(jours=31):
    res = []
    for l in Logement.query.options(selectinload(Logement.loyers)).filter_by(actif=True):
        p = l.prochaine_echeance()
        if p and (p[1] - aujourdhui()).days <= jours:
            res.append(dict(logement=l, debut=p[0], limite=p[1], montant=l.montant_echeance,
                            jours=(p[1] - aujourdhui()).days, periode=periode_libelle(p[0], l.periodicite)))
    return sorted(res, key=lambda x: x["limite"])


def factures_impayees(type_energie=None):
    q = FactureEnergie.query.options(selectinload(FactureEnergie.logement)) \
        .filter(FactureEnergie.date_paiement.is_(None))
    if type_energie:
        q = q.filter(FactureEnergie.type_energie == type_energie)
    return q


def visibles_reparations():
    q = Reparation.query.options(selectinload(Reparation.logement), selectinload(Reparation.signale_par))
    if current_user.occupant:
        q = q.filter(Reparation.logement_id == (current_user.logement_id or -1))
    return q


def peut_voir_reparation(r):
    return not current_user.occupant or r.logement_id == current_user.logement_id


def couts_mensuels(nb=6):
    """Dépenses des `nb` derniers mois, par poste (loyers payés, électricité, eau, réparations, billets)."""
    debut = mois_ajoutes(aujourdhui().replace(day=1), -(nb - 1))
    mois = [mois_ajoutes(debut, i) for i in range(nb)]
    data = {m: defaultdict(int) for m in mois}

    def ajouter(d, poste, montant):
        if d and montant:
            m = d.replace(day=1)
            if m in data:
                data[m][poste] += montant

    for l in Loyer.query.filter(Loyer.date_paiement >= debut):
        ajouter(l.date_paiement, "loyers", l.montant)
    for f in FactureEnergie.query.filter(FactureEnergie.periode >= debut):
        ajouter(f.periode, f.type_energie, f.montant)
    for r in Reparation.query.filter(Reparation.cout.isnot(None)):
        ajouter(r.date_intervention or (r.cloturee_le.date() if r.cloturee_le else r.signale_le.date()),
                "reparations", r.cout)
    for b in Billet.query.filter(Billet.date_depart >= debut, Billet.statut != "annule"):
        ajouter(b.date_depart, "billets", b.montant)
    return [dict(mois=m, libelle=mois_libelle(m, True), postes=dict(data[m]), total=sum(data[m].values()))
            for m in mois]


def a_surveiller(avec_documents=True):
    """Liste unique des points d'attention, du plus grave au moins grave.

    Sans les visas / cartes de séjour / passeports quand avec_documents=False (tableau de bord).
    """
    s, items = seuil_docs(), []
    for d in (documents_en_vigueur() if avec_documents else Document.query.filter(False)).filter(Document.date_expiration <= aujourdhui() + timedelta(days=s)) \
            .order_by(Document.date_expiration):
        j = d.jours_restants
        items.append(dict(niveau="critique" if j <= 15 else "alerte", icone="id" if d.type_doc == "carte_sejour" else "stamp",
                          titre=f"{d.type_libelle} de {d.personne.nom}"
                          + (f" ({d.personne.entreprise_nom})" if d.personne.entreprise_nom else ""),
                          texte=(f"Expiré depuis {-j} jour{'s' if -j > 1 else ''}" if j < 0 else
                                 "Expire aujourd'hui" if j == 0 else f"Expire dans {j} jour{'s' if j > 1 else ''}")
                          + f" ({d.date_expiration:%d/%m/%Y})"
                          + (f" · {RENOUVELLEMENT[d.renouvellement]}" if d.renouvellement else " · commencer les procédures de renouvellement"),
                          lien=url_for("document_fiche", did=d.id), tri=j))
    for p in Personne.query.filter(Personne.actif.is_(True) if avec_documents else False, Personne.passeport_expiration.isnot(None),
                                   Personne.passeport_expiration <= aujourdhui() + timedelta(days=s)):
        j = (p.passeport_expiration - aujourdhui()).days
        items.append(dict(niveau="critique" if j <= 15 else "alerte", icone="user", titre=f"Passeport de {p.nom}",
                          texte=(f"Expiré depuis {-j} j" if j < 0 else f"Expire dans {j} j")
                          + f" ({p.passeport_expiration:%d/%m/%Y})",
                          lien=url_for("personne_fiche", pid=p.id), tri=j))
    for e in loyers_dus():
        items.append(dict(niveau="critique" if e["jours"] > 15 else "alerte", icone="key",
                          titre=f"Loyer impayé — {e['logement'].libelle}",
                          texte=f"{e['periode']} · {_milliers(e['montant'])} FCFA · échu depuis {e['jours']} j",
                          lien=url_for("loyers"), tri=-e["jours"]))
    for f in factures_impayees().filter(FactureEnergie.date_echeance < aujourdhui()):
        j = (aujourdhui() - f.date_echeance).days
        items.append(dict(niveau="critique" if j > 15 else "alerte", icone="bolt" if f.type_energie == "electricite" else "drop",
                          titre=f"Facture {f.type_libelle.lower()} en retard — {f.logement.libelle}",
                          texte=f"{mois_libelle(f.periode)} · {_milliers(f.montant)} FCFA · échéance dépassée de {j} j",
                          lien=url_for("factures", type_energie=f.type_energie, statut="retard"), tri=-j))
    for r in Reparation.query.options(selectinload(Reparation.logement)) \
            .filter(Reparation.statut.in_(REPARATIONS_OUVERTES)):
        if r.urgence == "urgente" or r.jours_ouverte > 7:
            items.append(dict(niveau="critique" if r.urgence == "urgente" else "alerte", icone="wrench",
                              titre=f"{'Réparation urgente' if r.urgence == 'urgente' else 'Réparation en attente'} — {r.logement.libelle}",
                              texte=f"{r.titre} · {r.statut_libelle} · ouverte depuis {r.jours_ouverte} j",
                              lien=url_for("reparation_fiche", rid=r.id), tri=-r.jours_ouverte))
    for l in loyers_a_renouveler():
        j = l.jours_avant_fin
        items.append(dict(niveau="critique" if j <= 7 else "alerte", icone="home",
                          titre=f"Loyer à payer — {l.libelle}",
                          texte=(f"Payé jusqu'au {l.fin_payee:%d/%m/%Y}, en retard de {-j} j" if j < 0
                                 else f"Payé jusqu'au {l.fin_payee:%d/%m/%Y} (dans {j} j)")
                          + (f" · {_milliers(l.montant_a_payer)} FCFA" if l.montant_a_payer else "")
                          + (f" · {l.residents}" if l.residents else ""),
                          lien=url_for("logement_fiche", lid=l.id), tri=j))
    items.sort(key=lambda x: (x["niveau"] != "critique", x["tri"]))
    return items


# --------------------------------------------------------------------------- #
#  Filtres et contexte des gabarits
# --------------------------------------------------------------------------- #

def register_filters(app):
    app.jinja_env.globals["timedelta_jours"] = lambda n: timedelta(days=n)
    app.jinja_env.filters["fcfa"] = lambda v: "—" if v is None else f"{_milliers(v)} FCFA"
    app.jinja_env.filters["nombre"] = lambda v: "" if v is None else _milliers(v)
    app.jinja_env.filters["compact"] = lambda v: "0" if not v else (
        f"{v / 1e6:.1f} M".replace(".", ",").replace(",0 M", " M") if v >= 1e6 else f"{round(v / 1e3)} k")
    app.jinja_env.filters["date"] = lambda d: d.strftime("%d/%m/%Y") if d else "—"
    app.jinja_env.filters["dateheure"] = lambda d: d.strftime("%d/%m/%Y %H:%M") if d else "—"
    app.jinja_env.filters["mois"] = mois_libelle
    app.jinja_env.filters["taille"] = lambda o: f"{o / 1024:.0f} Ko" if o < 1024 * 1024 else f"{o / 1048576:.1f} Mo".replace(".", ",")
    app.jinja_env.filters["decimal"] = lambda v: "—" if v is None else f"{v:,.2f}".replace(",", " ").replace(".", ",").rstrip("0").rstrip(",")

    @app.context_processor
    def contexte():
        def url_avec(**kw):
            args = request.args.to_dict()
            args.update(kw)
            return url_for(request.endpoint, **(request.view_args or {}), **args)
        nb_alertes, docs_notif, loyers_notif = 0, None, None
        if current_user.is_authenticated and not current_user.occupant and request.endpoint not in ("static", None):
            ep = request.endpoint
            nb_alertes = len(a_surveiller(avec_documents=False))
            # Chaque sous-module n'affiche que ses propres alertes
            dans_docs = ep.startswith(("document", "entreprise", "personne", "personnel"))
            dans_logements = ep.startswith(("logement", "loyer"))
            proches = documents_en_vigueur().filter(
                Document.date_expiration <= aujourdhui() + timedelta(days=seuil_docs())).all() if dans_docs else []
            if proches:
                docs_notif = dict(total=len(proches), expires=sum(1 for d in proches if d.jours_restants < 0),
                                  a_lancer=sum(1 for d in proches if d.renouvellement in ("", "a_lancer")),
                                  premier=min(proches, key=lambda d: d.date_expiration))
            fins = loyers_a_renouveler() if dans_logements else []
            if fins:
                loyers_notif = dict(total=len(fins), echus=sum(1 for l in fins if l.jours_avant_fin < 0), premier=fins[0])
        return dict(ROLES=ROLES, SOUS_MODULES=SOUS_MODULES, TYPES_DOCUMENT=TYPES_DOCUMENT,
                    RENOUVELLEMENT=RENOUVELLEMENT, MOTIFS_BILLET=MOTIFS_BILLET, STATUTS_BILLET=STATUTS_BILLET, TYPES_DEPENSE_VOYAGE=TYPES_DEPENSE_VOYAGE,
                    TYPES_ENERGIE=TYPES_ENERGIE, UNITES=UNITES, FOURNISSEURS=FOURNISSEURS,
                    STATUTS_REPARATION=STATUTS_REPARATION, URGENCES=URGENCES, PERIODICITES=PERIODICITES,
                    PORTAIL_URL=(os.environ.get("PORTAIL_URL") or "").strip() or None,
                    url_avec=url_avec, maintenant=now(), aujourdhui=aujourdhui(), seuil=seuil_docs(),
                    nb_alertes=nb_alertes, docs_notif=docs_notif, loyers_notif=loyers_notif, seuil_loyer=seuil_bail(), periode_libelle=periode_libelle, options_de=F.options_de)


# --------------------------------------------------------------------------- #
#  Routes
# --------------------------------------------------------------------------- #

_echecs = {}
_jetons_utilises = {}


def register_routes(app):

    @app.after_request
    def entetes_securite(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        if not getattr(resp, "piece_jointe", False):
            resp.headers["X-Frame-Options"] = "DENY"
            resp.headers["Content-Security-Policy"] = (
                "default-src 'self'; style-src 'self' https://fonts.googleapis.com; "
                "font-src 'self' https://fonts.gstatic.com; img-src 'self' data: blob:; "
                "script-src 'self'; form-action 'self'; frame-ancestors 'none'")
        return resp

    @app.errorhandler(CSRFError)
    def csrf_erreur(e):
        flash("Votre session a expiré. Renvoyez le formulaire.", "erreur")
        return redirect(request.referrer or url_for("accueil"))

    @app.errorhandler(403)
    def interdit(e):
        return render_template("erreur.html", code=403, message="Vous n'avez pas les droits pour cette action."), 403

    @app.errorhandler(404)
    def introuvable(e):
        return render_template("erreur.html", code=404, message="Cette page ou cet élément n'existe pas."), 404

    @app.errorhandler(413)
    def trop_gros(e):
        flash(f"Fichiers trop volumineux : {NB_MAX_PIECES} fichiers de 10 Mo maximum.", "erreur")
        return redirect(request.referrer or url_for("accueil"))

    @app.errorhandler(500)
    def erreur_serveur(e):
        db.session.rollback()
        return render_template("erreur.html", code=500,
                               message="Une erreur inattendue s'est produite. Réessayez dans un instant."), 500

    @app.route("/sante")
    def sante():
        db.session.execute(db.text("SELECT 1"))
        return {"statut": "ok"}

    # ---------------- Authentification ---------------- #

    @app.route("/connexion", methods=["GET", "POST"])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for("accueil"))
        portail = (os.environ.get("PORTAIL_URL") or "").strip()
        if portail:
            # Connexion unique : pas de page de connexion propre au module, tout passe par le portail
            base = portail.rstrip("/")
            base = base if base.endswith("/modules") else base + "/modules"
            return redirect(base + "/services")
        email = ""
        if request.method == "POST":
            email = (request.form.get("email") or "").strip().lower()
            cle = f"{request.remote_addr}|{email}"
            nb, debut = _echecs.get(cle, (0, time.time()))
            if nb >= 5 and time.time() - debut < 600:
                flash("Trop de tentatives. Réessayez dans 10 minutes.", "erreur")
                return render_template("login.html", email=email), 429
            u = User.query.filter_by(email=email).first()
            if u and u.actif and u.check_password(request.form.get("password", "")):
                _echecs.pop(cle, None)
                login_user(u, remember=bool(request.form.get("souvenir")))
                u.derniere_connexion = now()
                journaliser("Connexion", u.email)
                db.session.commit()
                suite = request.args.get("next", "")
                if not suite.startswith("/") or suite.startswith("//"):
                    suite = url_for("accueil")
                return redirect(suite)
            _echecs[cle] = (nb + 1, debut if nb else time.time())
            flash("Identifiant ou mot de passe incorrect.", "erreur")
        return render_template("login.html", email=email)

    def _sso_lire(jeton):
        from itsdangerous import BadData, URLSafeTimedSerializer
        secret = os.environ.get("SSO_SECRET")
        if not secret:
            abort(404)
        try:
            d = URLSafeTimedSerializer(secret, salt="futura-sso").loads(jeton or "", max_age=60)
        except BadData:
            return None
        return d if isinstance(d, dict) and d.get("m") == "services" and d.get("email") else None

    @app.route("/sso")
    def sso():
        """Connexion unique depuis le portail Futura (jeton signé, 60 s, usage unique)."""
        d = _sso_lire(request.args.get("jeton"))
        if not d or not d.get("n"):
            return render_template("erreur.html", code=401, message="Lien de connexion expiré : rouvrez le module depuis le portail."), 401
        t = time.time()
        for k in [k for k, v in _jetons_utilises.items() if t - v > 120]:
            _jetons_utilises.pop(k, None)
        if d["n"] in _jetons_utilises:
            return render_template("erreur.html", code=401, message="Lien de connexion déjà utilisé : rouvrez le module depuis le portail."), 401
        _jetons_utilises[d["n"]] = t
        email = d["email"].strip().lower()
        u = User.query.filter(func.lower(User.email) == email).first()
        role = d.get("r")
        if role in ROLES:      # accès attribué depuis le portail : le portail fait foi
            if not u:
                u = User(email=email, nom=(d.get("nom") or email.split("@")[0])[:120], role=role, actif=True)
                u.set_password(_secrets.token_urlsafe(32))
                db.session.add(u)
                db.session.flush()
                journaliser("Compte créé depuis le portail", u.email, ROLES[role])
            elif u.role != role or not u.actif:
                journaliser("Accès mis à jour depuis le portail", u.email,
                            f"{ROLES.get(u.role, u.role)} → {ROLES[role]}")
                u.role, u.actif = role, True
        if not u or not u.actif:
            return render_template("erreur.html", code=403, message=(
                "Vous n'avez pas de compte actif dans Services généraux. Demandez à l'administrateur "
                "de vous créer un accès avec votre adresse e-mail.")), 403
        if current_user.is_authenticated and current_user.id != u.id:
            logout_user()
        login_user(u)
        u.derniere_connexion = now()
        journaliser("Connexion (portail Futura)", u.email)
        db.session.commit()
        return redirect(url_for("accueil"))

    @app.route("/sso/acces")
    def sso_acces():
        d = _sso_lire(request.args.get("jeton"))
        if not d:
            return {"erreur": "jeton invalide"}, 403
        u = User.query.filter(func.lower(User.email) == d["email"].strip().lower()).first()
        return {"acces": bool(u and u.actif)}

    @app.route("/sso/comptes")
    def sso_comptes():
        """Le portail lit les comptes de ce module et leur rôle (question signée), pour recopier les accès."""
        d = _sso_lire(request.args.get("jeton"))
        if not d or d.get("q") != "comptes":
            return {"erreur": "jeton invalide"}, 403
        return {"comptes": [{"email": u.email.lower(), "nom": u.nom, "role": u.role, "actif": bool(u.actif)}
                            for u in User.query.order_by(User.email)]}

    @app.route("/deconnexion", methods=["POST"])
    @login_required
    def logout():
        logout_user()
        flash("Vous êtes déconnecté.", "info")
        return redirect((os.environ.get("PORTAIL_URL") or "").strip() or url_for("login"))

    # ---------------- Accueil : les 7 sous-modules ---------------- #

    @app.route("/")
    @login_required
    def accueil():
        if current_user.occupant:
            return redirect(url_for("mon_logement"))
        cartes = {}
        s = stats_documents(None)
        sv, sc = stats_documents("visa"), stats_documents("carte_sejour")
        cartes["documents"] = dict(stats=[(s["valides"], "valides", ""), (s["alerte"], "à renouveler", "alerte"),
                                          (s["expires"], "expirés", "ko")],
                                   pied=f"{Entreprise.query.filter_by(actif=True).count()} entreprise(s) · {sv['total']} visa(s) · "
                                        f"{sc['total']} carte(s) de séjour · alerte {seuil_docs()} j avant la fin",
                                   alerte=s["alerte"] + s["expires"], lien=url_for("document_tableau_bord"))
        a_venir = Billet.query.filter(Billet.date_depart >= aujourdhui(), Billet.statut.in_(("reserve", "emis")))
        debut_annee = aujourdhui().replace(month=1, day=1)
        ce_mois = Billet.query.filter(Billet.date_depart >= aujourdhui().replace(day=1),
                                      Billet.date_depart < mois_ajoutes(aujourdhui().replace(day=1), 1),
                                      Billet.statut != "annule").count()
        cout_an = db.session.query(func.coalesce(func.sum(Billet.montant), 0)) \
            .filter(Billet.date_depart >= debut_annee, Billet.statut != "annule").scalar()
        prochains = a_venir.filter(Billet.date_depart <= aujourdhui() + timedelta(days=14)).count()
        cartes["billets"] = dict(stats=[(a_venir.count(), "à venir", ""), (ce_mois, "ce mois-ci", ""),
                                        (prochains, "sous 14 jours", "alerte" if prochains else "")],
                                 pied=f"{_milliers(cout_an)} FCFA dépensés en {aujourdhui().year}",
                                 alerte=0, info=prochains, lien=url_for("billet_tableau_bord"))
        dus = loyers_dus()
        nb_logements = Logement.query.filter_by(actif=True).count()
        cartes["loyers"] = dict(stats=[(nb_logements, "logements", ""), (len(dus), "en retard", "ko"),
                                       (len(loyers_a_venir()), "dus sous 30 j", "")],
                                pied=f"{_milliers(sum(e['montant'] for e in dus))} FCFA d'impayés",
                                alerte=len(dus), lien=url_for("logement_tableau_bord"))
        for code in ("electricite", "eau"):
            imp = factures_impayees(code).all()
            retard = [f for f in imp if f.niveau == "retard"]
            mois_c = FactureEnergie.query.filter(FactureEnergie.type_energie == code,
                                                 FactureEnergie.periode == mois_ajoutes(aujourdhui().replace(day=1), -1)).count()
            cartes[code] = dict(stats=[(len(imp), "à payer", ""), (len(retard), "en retard", "ko"),
                                       (mois_c, "le mois dernier", "")],
                                pied=f"{_milliers(sum(f.montant for f in imp))} FCFA à payer",
                                alerte=len(retard), lien=url_for("facture_tableau_bord", type_energie=code))
        ouvertes = Reparation.query.filter(Reparation.statut.in_(REPARATIONS_OUVERTES))
        urgentes = ouvertes.filter(Reparation.urgence == "urgente").count()
        terminees = Reparation.query.filter(Reparation.statut == "terminee",
                                            Reparation.cloturee_le >= now().replace(day=1, hour=0, minute=0, second=0)).count()
        nouvelles = Reparation.query.filter_by(statut="signalee").count()
        cartes["reparations"] = dict(stats=[(ouvertes.count(), "en cours", ""), (urgentes, "urgentes", "ko"),
                                            (terminees, "terminées ce mois", "ok")],
                                     pied=f"{nouvelles} nouvelle{'s' if nouvelles > 1 else ''} demande{'s' if nouvelles > 1 else ''} à prendre en charge",
                                     alerte=urgentes, info=nouvelles, lien=url_for("reparation_tableau_bord"))
        familles = {}
        for code, m in SOUS_MODULES.items():
            familles.setdefault(m["famille"], []).append(dict(m, code=code, **cartes[code]))
        return render_template("accueil.html", familles=familles)

    @app.route("/tableau-de-bord")
    @lecture
    def tableau_de_bord():
        """Remplacé par un tableau de bord par sous-module : retour à la liste des sous-modules."""
        return redirect(url_for("accueil"))

    # ---------------- Tableaux de bord : un par sous-module ---------------- #

    def _mois_derniers(nb):
        debut = mois_ajoutes(aujourdhui().replace(day=1), -(nb - 1))
        return [mois_ajoutes(debut, i) for i in range(nb)]

    @app.route("/visas/tableau-de-bord")
    @lecture
    def document_tableau_bord():
        s, auj = seuil_docs(), aujourdhui()
        docs = documents_en_vigueur().options(selectinload(Document.personne).selectinload(Personne.entreprise)).all()
        def j(d): return (d.date_expiration - auj).days
        valides = [d for d in docs if j(d) > s]
        a_renouveler = [d for d in docs if 0 <= j(d) <= s]
        expires = [d for d in docs if j(d) < 0]
        demarches = [d for d in docs if d.renouvellement in ("a_lancer", "en_cours")]
        personnes = {d.personne_id for d in docs}
        kpis = dict(personnes=len(personnes), visas=sum(1 for d in docs if d.type_doc == "visa"),
                    cartes=sum(1 for d in docs if d.type_doc == "carte_sejour"), valides=len(valides),
                    a_renouveler=len(a_renouveler), expires=len(expires), demarches=len(demarches))
        par_ent = {}
        for d in docs:
            e = par_ent.setdefault(d.personne.entreprise_nom or "Sans entreprise",
                                   dict(personnes=set(), visas=0, cartes=0, a_renouveler=0, expires=0))
            e["personnes"].add(d.personne_id)
            e["visas" if d.type_doc == "visa" else "cartes"] += 1
            if j(d) < 0:
                e["expires"] += 1
            elif j(d) <= s:
                e["a_renouveler"] += 1
        par_ent = sorted(((k, dict(v, personnes=len(v["personnes"]))) for k, v in par_ent.items()),
                         key=lambda kv: -kv[1]["personnes"])
        nat = defaultdict(set)
        for d in docs:
            nat[(d.personne.nationalite or "Non précisée").strip().title()].add(d.personne_id)
        nationalites = sorted(((k, len(v)) for k, v in nat.items()), key=lambda kv: -kv[1])
        mois = [mois_ajoutes(auj.replace(day=1), i) for i in range(6)]
        echeancier = [(mois_libelle(m, court=True), sum(1 for d in docs if d.date_expiration.replace(day=1) == m)) for m in mois]
        prochaines = sorted((d for d in docs if j(d) <= 90), key=lambda d: d.date_expiration)[:12]
        return render_template("tdb_visas.html", kpis=kpis, par_ent=par_ent, nationalites=nationalites[:10],
                               echeancier=echeancier, max_ech=max([n for _, n in echeancier] + [1]),
                               prochaines=prochaines, seuil=s)

    @app.route("/billets/tableau-de-bord")
    @lecture
    def billet_tableau_bord():
        auj = aujourdhui()
        debut_an = auj.replace(month=1, day=1)
        valides = Billet.query.options(selectinload(Billet.personne)).filter(Billet.statut != "annule")
        annee = valides.filter(Billet.date_depart >= debut_an, Billet.date_depart < debut_an.replace(year=auj.year + 1)).all()
        a_venir = valides.filter(Billet.date_depart >= auj, Billet.statut.in_(("reserve", "emis"))) \
            .order_by(Billet.date_depart).all()
        ce_mois = [b for b in annee if b.date_depart.replace(day=1) == auj.replace(day=1)]
        non_regles = valides.filter(Billet.paye.is_(False)).all()
        agences = defaultdict(lambda: [0, 0, 0])
        for b in annee:
            a = agences[b.agence or "Sans agence"]
            a[0] += 1
            a[1] += b.montant or 0
            if b.paye is False:
                a[2] += b.montant or 0
        kpis = dict(a_venir=len(a_venir), sous_30=sum(1 for b in a_venir if (b.date_depart - auj).days <= 30),
                    non_regle=sum(b.montant or 0 for b in non_regles), non_regle_nb=len(non_regles),
                    annee_nb=len(annee), annee_cout=sum(b.montant or 0 for b in annee),
                    mois_nb=len(ce_mois), mois_cout=sum(b.montant or 0 for b in ce_mois),
                    reserves=sum(1 for b in a_venir if b.statut == "reserve"))
        par_motif = defaultdict(lambda: [0, 0])
        par_dest = defaultdict(lambda: [0, 0])
        for b in annee:
            par_motif[MOTIFS_BILLET.get(b.motif, b.motif)][0] += 1
            par_motif[MOTIFS_BILLET.get(b.motif, b.motif)][1] += b.montant or 0
            par_dest[b.arrivee][0] += 1
            par_dest[b.arrivee][1] += b.montant or 0
        mois = _mois_derniers(6)
        evolution = [(mois_libelle(m, court=True), sum(b.montant or 0 for b in valides.filter(
            Billet.date_depart >= m, Billet.date_depart < mois_ajoutes(m, 1)))) for m in mois]
        return render_template("tdb_billets.html", kpis=kpis, a_venir=a_venir[:10], annee=auj.year,
                               agences=sorted(agences.items(), key=lambda kv: -kv[1][1]),
                               par_motif=sorted(par_motif.items(), key=lambda kv: -kv[1][1]),
                               par_dest=sorted(par_dest.items(), key=lambda kv: -kv[1][0])[:8],
                               evolution=evolution, max_evo=max([v for _, v in evolution] + [1]))

    @app.route("/logements/tableau-de-bord")
    @lecture
    def logement_tableau_bord():
        loues = Logement.query.options(selectinload(Logement.loyers)).filter(Logement.actif.is_(True)).all()
        par_ville = {}
        for l in loues:
            v = par_ville.setdefault(l.ville or "Ville non précisée", {"nb": 0, "loyer": 0, "charges": 0, "total": 0,
                                                                      "caution": 0, "nb_caution": 0})
            v["nb"] += 1
            v["loyer"] += l.loyer_hors_charges
            v["charges"] += l.charges_mensuelles
            v["total"] += l.mensuel_total
            if l.caution:
                v["caution"] += l.caution
                v["nb_caution"] += 1
        villes = sorted(par_ville.items(), key=lambda kv: (kv[0] == "Ville non précisée", -kv[1]["nb"], kv[0]))
        groupe = {k: sum(v[k] for v in par_ville.values()) for k in ("nb", "loyer", "charges", "total", "caution", "nb_caution")}
        freq = defaultdict(int)
        for l in loues:
            freq[l.mois_periode or 0] += 1
        frequences = sorted(((f"{k} mois" if k else "Non renseignée", n) for k, n in freq.items()),
                            key=lambda kv: (kv[0] == "Non renseignée", int(kv[0].split()[0]) if kv[0][0].isdigit() else 0))
        fins = sorted((l for l in loues if l.jours_avant_fin is not None and l.jours_avant_fin <= 60),
                      key=lambda l: l.fin_payee)
        dus = loyers_dus()
        bat = defaultdict(lambda: [0, 0])
        for l in loues:
            bat[l.batiment or l.nom][0] += 1
            bat[l.batiment or l.nom][1] += l.mensuel_total
        return render_template("tdb_logements.html", villes=villes, groupe=groupe, frequences=frequences,
                               max_freq=max([n for _, n in frequences] + [1]), fins=fins, dus=dus,
                               batiments=sorted(bat.items(), key=lambda kv: -kv[1][1])[:10],
                               separees=request.args.get("charges") == "separees")

    @app.route("/factures/<type_energie>/tableau-de-bord")
    @lecture
    def facture_tableau_bord(type_energie):
        if type_energie not in TYPES_ENERGIE:
            abort(404)
        auj = aujourdhui()
        q = FactureEnergie.query.options(selectinload(FactureEnergie.logement)).filter(FactureEnergie.type_energie == type_energie)
        imp = q.filter(FactureEnergie.date_paiement.is_(None)).all()
        retard = [f for f in imp if f.date_echeance and f.date_echeance < auj]
        douze = mois_ajoutes(auj.replace(day=1), -11)
        recentes = q.filter(FactureEnergie.periode >= douze).all()
        annee = [f for f in recentes if f.periode.year == auj.year]
        kpis = dict(a_payer=sum(f.montant for f in imp), a_payer_nb=len(imp),
                    retard=sum(f.montant for f in retard), retard_nb=len(retard),
                    annee=sum(f.montant for f in annee), annee_nb=len(annee),
                    moyenne=round(sum(f.montant for f in recentes) / 12) if recentes else 0,
                    conso=sum(float(f.consommation or 0) for f in recentes))
        mois = _mois_derniers(6)
        evolution = [(mois_libelle(m, court=True), sum(f.montant for f in recentes if f.periode == m)) for m in mois]
        par_log = defaultdict(lambda: [0, 0.0, 0])
        for f in recentes:
            k = f.logement.libelle
            par_log[k][0] += f.montant
            par_log[k][1] += float(f.consommation or 0)
            par_log[k][2] += 1
        proches = sorted((f for f in imp if f.date_echeance and 0 <= (f.date_echeance - auj).days <= 15),
                         key=lambda f: f.date_echeance)
        return render_template("tdb_factures.html", type_energie=type_energie, sm=type_energie,
                               libelle=TYPES_ENERGIE[type_energie], unite=UNITES[type_energie], kpis=kpis,
                               evolution=evolution, max_evo=max([v for _, v in evolution] + [1]),
                               par_log=sorted(par_log.items(), key=lambda kv: -kv[1][0])[:10],
                               retard=sorted(retard, key=lambda f: f.date_echeance), proches=proches)

    @app.route("/reparations/tableau-de-bord")
    @lecture
    def reparation_tableau_bord():
        if current_user.occupant:
            return redirect(url_for("reparations"))
        maintenant = now()
        debut_mois = maintenant.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        debut_an = debut_mois.replace(month=1)
        toutes = Reparation.query.options(selectinload(Reparation.logement)).all()
        ouvertes = [r for r in toutes if r.statut in REPARATIONS_OUVERTES]
        closes_90 = [r for r in toutes if r.cloturee_le and r.cloturee_le >= maintenant - timedelta(days=90)]
        delais = [(r.cloturee_le - r.signale_le).days for r in closes_90 if r.signale_le]
        kpis = dict(ouvertes=len(ouvertes), urgentes=sum(1 for r in ouvertes if r.urgence == "urgente"),
                    nouvelles=sum(1 for r in ouvertes if r.statut == "signalee"),
                    terminees_mois=sum(1 for r in toutes if r.statut == "terminee" and r.cloturee_le and r.cloturee_le >= debut_mois),
                    delai=round(sum(delais) / len(delais)) if delais else None,
                    cout_an=sum(r.cout or 0 for r in toutes if r.signale_le >= debut_an))
        par_statut = [(STATUTS_REPARATION[k], sum(1 for r in toutes if r.statut == k)) for k in STATUTS_REPARATION]
        cat = defaultdict(lambda: [0, 0])
        for r in toutes:
            if r.signale_le >= maintenant - timedelta(days=365):
                cat[r.categorie or "Autre"][0] += 1
                cat[r.categorie or "Autre"][1] += r.cout or 0
        log = defaultdict(lambda: [0, 0])
        for r in toutes:
            log[r.logement.libelle][0] += 1
            if r.statut in REPARATIONS_OUVERTES:
                log[r.logement.libelle][1] += 1
        anciennes = sorted(ouvertes, key=lambda r: r.signale_le)[:8]
        return render_template("tdb_reparations.html", kpis=kpis, par_statut=par_statut,
                               max_statut=max([n for _, n in par_statut] + [1]),
                               categories=sorted(cat.items(), key=lambda kv: -kv[1][0]),
                               logements=sorted(log.items(), key=lambda kv: (-kv[1][1], -kv[1][0]))[:8],
                               anciennes=anciennes)

    # ---------------- Personnel ---------------- #

    @app.route("/personnel")
    @lecture
    def personnel():
        q = Personne.query.options(selectinload(Personne.logement), selectinload(Personne.documents),
                                   selectinload(Personne.entreprise))
        ent = filtre_entreprise()
        if ent:
            q = q.filter(Personne.entreprise_id == ent.id)
        if request.args.get("statut") != "tous":
            q = q.filter(Personne.actif.is_(request.args.get("statut") != "inactifs"))
        r = recherche()
        if r:
            like = f"%{r}%"
            q = q.filter(or_(Personne.nom.ilike(like), Personne.matricule.ilike(like), Personne.poste.ilike(like),
                             Personne.societe.ilike(like), Personne.nationalite.ilike(like),
                             Personne.entreprise.has(Entreprise.nom.ilike(like))))
        page = q.order_by(Personne.nom).paginate(page=args_page(), per_page=PAR_PAGE, error_out=False)
        return render_template("personnel.html", page=page, ent=ent, entreprises=options_entreprises(toutes=True))

    def _doc_courant(p, type_doc):
        return next((d for d in p.documents if d.type_doc == type_doc and not d.remplace), None)
    app.jinja_env.globals["doc_courant"] = _doc_courant

    def formulaire_personne(p=None):
        if not Entreprise.query.first():
            flash("Créez d'abord l'entreprise (du groupe ou externe) à laquelle rattacher le personnel.", "info")
            return redirect(url_for("entreprise_nouvelle", suite=request.full_path))
        champs = F.champs_personne(options_logements(tous=True), options_entreprises(toutes=p is not None))
        if p is not None:
            champs.append(F.C("actif", "Toujours dans l'entreprise", "case"))
        if request.method == "POST":
            val, err, f = F.lire(champs)
            if not err:
                if p is None:
                    p = Personne(cree_par_id=current_user.id)
                    db.session.add(p)
                F.appliquer(champs, p, val)
                db.session.flush()
                src = request.args.get("source")
                journaliser("Personne enregistrée", p.nom, f"reprise depuis {src[:60]}" if src and p is not None else "")
                db.session.commit()
                flash(f"Fiche de {p.nom} enregistrée.", "succes")
                return redirect(url_for("personne_fiche", pid=p.id))
        else:
            f, err = F.depuis_objet(champs, p), {}
            if p is None and (request.args.get("entreprise") or "").isdigit():
                f["entreprise_id"] = request.args["entreprise"]
            if p is None:   # reprise depuis l'annuaire du portail
                for k in ("nom", "poste", "email", "telephone", "matricule"):
                    if request.args.get(k):
                        f[k] = request.args[k][:160]
        return render_template("formulaire.html", champs=champs, f=f, err=err, objet=p,
                               titre="Modifier la fiche" if p else "Nouvelle personne",
                               aide=(f"Informations reprises de « {request.args['source'][:60]} » : vérifiez-les, choisissez "
                                     "l'entreprise, puis enregistrez." if p is None and request.args.get("source") else None),
                               ariane=[("Personnel", url_for("personnel"))],
                               retour=url_for("personne_fiche", pid=p.id) if p else url_for("personnel"))

    @app.route("/personnel/ajouter")
    @gestion
    def personne_ajouter():
        """Ajouter une personne : la reprendre d'un autre module (annuaire du portail) ou la saisir."""
        q = recherche()
        ent = filtre_entreprise()
        resultats, erreur = (chercher_annuaire(q) if len(q) >= 2 else ([], None))
        existants = Personne.query.options(selectinload(Personne.entreprise)).all()
        par_email = {p.email.lower(): p for p in existants if p.email}
        par_nom = {p.nom.strip().lower(): p for p in existants}
        ents = {e.nom.strip().lower(): e for e in Entreprise.query}
        for r in resultats:
            nom = f"{r.get('prenom', '')} {r.get('nom', '')}".strip()
            r["nom_complet"] = nom
            r["deja"] = par_email.get((r.get("email") or "").lower()) or par_nom.get(nom.lower())
            e = ent or ents.get((r.get("entite") or "").strip().lower())
            r["lien"] = url_for("personne_nouvelle", nom=nom, poste=r.get("poste") or None, email=r.get("email") or None,
                                telephone=r.get("telephone") or None, matricule=r.get("matricule") or None,
                                entreprise=e.id if e else None, source=r.get("source"))
        return render_template("personne_ajouter.html", q=q, ent=ent, resultats=resultats, erreur=erreur,
                               module=SOUS_MODULES["documents"])

    @app.route("/personnel/nouveau", methods=["GET", "POST"])
    @gestion
    def personne_nouvelle():
        return formulaire_personne()

    @app.route("/personnel/<int:pid>/modifier", methods=["GET", "POST"])
    @gestion
    def personne_modifier(pid):
        return formulaire_personne(ou_404(Personne, pid))

    @app.route("/personnel/<int:pid>/supprimer", methods=["POST"])
    @gestion
    def personne_supprimer(pid):
        """Supprime une personne avec ses visas, cartes de séjour, billets et pièces jointes."""
        p = ou_404(Personne, pid)
        nom, eid = p.nom, p.entreprise_id
        if request.form.get("confirmation", "").strip().upper() != "SUPPRIMER":
            flash("Tapez SUPPRIMER pour confirmer la suppression.", "erreur")
            return redirect(url_for("personne_fiche", pid=p.id) + "#supprimer")
        nb_docs, nb_billets = len(p.documents), len(p.billets)
        for d in p.documents:
            supprimer_pieces("document", d.id)
        for b in p.billets:
            supprimer_pieces("billet", b.id)
        supprimer_pieces("personne", p.id)
        db.session.delete(p)
        journaliser("Personne supprimée", nom, f"{nb_docs} visa(s) / carte(s), {nb_billets} billet(s) supprimé(s)")
        db.session.commit()
        flash(f"{nom} a été supprimé(e), avec {nb_docs} visa(s) / carte(s) et {nb_billets} billet(s).", "succes")
        return redirect(url_for("entreprise_fiche", eid=eid) if eid else url_for("personnel"))

    @app.route("/personnel/<int:pid>")
    @lecture
    def personne_fiche(pid):
        p = ou_404(Personne, pid)
        cout_billets = sum(b.montant or 0 for b in p.billets if b.statut != "annule")
        return render_template("personne_fiche.html", p=p, pieces=pieces_de("personne", p.id),
                               cout_billets=cout_billets)

    @app.route("/personnel/export")
    @lecture
    def personnel_export():
        lignes = []
        for p in Personne.query.options(selectinload(Personne.documents), selectinload(Personne.logement)) \
                .order_by(Personne.nom):
            v, c = _doc_courant(p, "visa"), _doc_courant(p, "carte_sejour")
            lignes.append([p.nom, p.matricule, p.poste, p.entreprise_nom, p.nationalite, p.telephone, p.email,
                           p.passeport_numero, p.passeport_expiration, v.date_expiration if v else None,
                           c.date_expiration if c else None, p.logement.libelle if p.logement else "",
                           "Oui" if p.actif else "Non"])
        return exporter_excel("personnel", "Personnel", [
            "Nom", "Matricule", "Poste", "Entreprise", "Nationalité", "Téléphone", "E-mail", "Passeport",
            "Passeport expire le", "Visa expire le", "Carte de séjour expire le", "Logement", "Actif"],
            lignes, formats={8: "date", 9: "date", 10: "date"},
            largeurs=[28, 12, 22, 20, 14, 16, 26, 14, 14, 14, 14, 28, 8])

    # ---------------- Entreprises (groupe et externes) ---------------- #

    @app.route("/entreprises")
    @lecture
    def entreprises():
        statut = request.args.get("statut", "actives")
        q = Entreprise.query.options(selectinload(Entreprise.personnes))
        if statut != "toutes":
            q = q.filter(Entreprise.actif.is_(statut == "actives"))
        if request.args.get("type") in TYPES_ENTREPRISE:
            q = q.filter(Entreprise.type_entreprise == request.args["type"])
        liste = q.order_by(Entreprise.type_entreprise.desc(), Entreprise.nom).all()
        stats = {b["e"].id: b for b in barre_entreprises()}
        return render_template("entreprises.html", liste=liste, stats=stats, module=SOUS_MODULES["documents"])

    def formulaire_entreprise(e=None):
        champs = F.champs_entreprise()
        if e is not None:
            champs.append(F.C("actif", "Entreprise active (dossiers encore suivis)", "case"))
        if request.method == "POST":
            val, err, f = F.lire(champs)
            if val.get("nom"):
                autre = Entreprise.query.filter(func.lower(Entreprise.nom) == val["nom"].lower())
                if e is not None:
                    autre = autre.filter(Entreprise.id != e.id)
                if autre.first():
                    err["nom"] = "Une entreprise porte déjà ce nom."
            if not err:
                nouveau = e is None
                if nouveau:
                    e = Entreprise()
                    db.session.add(e)
                F.appliquer(champs, e, val)
                db.session.flush()
                journaliser(f"Entreprise {'créée' if nouveau else 'modifiée'}", e.nom, e.type_libelle)
                db.session.commit()
                flash(f"Entreprise « {e.nom} » enregistrée.", "succes")
                suite = request.args.get("suite", "")
                if nouveau and suite.startswith("/") and not suite.startswith("//"):
                    return redirect(suite)
                return redirect(url_for("entreprise_fiche", eid=e.id))
        else:
            f, err = F.depuis_objet(champs, e), {}
        return render_template("formulaire.html", champs=champs, f=f, err=err, objet=e, sous_module="documents",
                               titre="Modifier l'entreprise" if e else "Nouvelle entreprise",
                               aide=None if e else "Entreprise du groupe, ou entreprise externe pour laquelle la RH "
                                                   "demande des visas et cartes de séjour.",
                               ariane=[("Visas et cartes de séjour", url_for("documents")), ("Entreprises", url_for("entreprises"))],
                               retour=url_for("entreprise_fiche", eid=e.id) if e else url_for("entreprises"))

    @app.route("/entreprises/nouvelle", methods=["GET", "POST"])
    @gestion
    def entreprise_nouvelle():
        return formulaire_entreprise()

    @app.route("/entreprise/<int:eid>/modifier", methods=["GET", "POST"])
    @gestion
    def entreprise_modifier(eid):
        return formulaire_entreprise(ou_404(Entreprise, eid))

    @app.route("/entreprise/<int:eid>")
    @lecture
    def entreprise_fiche(eid):
        e = ou_404(Entreprise, eid)
        statut = request.args.get("statut", "actifs")
        personnes = Personne.query.options(selectinload(Personne.documents)).filter(Personne.entreprise_id == e.id)
        if statut != "tous":
            personnes = personnes.filter(Personne.actif.is_(statut == "actifs"))
        personnes = personnes.order_by(Personne.nom).all()
        cout = db.session.query(func.coalesce(func.sum(Document.cout), 0)).join(Personne) \
            .filter(Personne.entreprise_id == e.id, Document.date_delivrance >= aujourdhui().replace(month=1, day=1)).scalar()
        return render_template("entreprise_fiche.html", e=e, personnes=personnes, stats=stats_documents(None, e),
                               cout=cout, pieces=pieces_de("entreprise", e.id), module=SOUS_MODULES["documents"])

    # ---------------- Visas et cartes de séjour ---------------- #

    def type_doc_ou_404(type_doc):
        if type_doc not in TYPES_DOCUMENT and type_doc != "tous":
            abort(404)
        return type_doc

    def requete_documents(type_doc):
        s = seuil_docs()
        q = Document.query.options(selectinload(Document.personne)).join(Personne)
        if type_doc in TYPES_DOCUMENT:
            q = q.filter(Document.type_doc == type_doc)
        ent = filtre_entreprise()
        if ent:
            q = q.filter(Personne.entreprise_id == ent.id)
        statut = request.args.get("statut", "en_vigueur")
        j = aujourdhui()
        if statut != "historique":
            q = q.filter(Document.remplace.is_(False), Personne.actif.is_(True))
        if statut == "a_renouveler":
            q = q.filter(Document.date_expiration >= j, Document.date_expiration <= j + timedelta(days=s))
        elif statut == "a_traiter":
            q = q.filter(Document.date_expiration <= j + timedelta(days=s))
        elif statut == "expires":
            q = q.filter(Document.date_expiration < j)
        elif statut == "valides":
            q = q.filter(Document.date_expiration > j + timedelta(days=s))
        if request.args.get("renouvellement") in RENOUVELLEMENT:
            q = q.filter(Document.renouvellement == request.args["renouvellement"])
        r = recherche()
        if r:
            like = f"%{r}%"
            q = q.filter(or_(Personne.nom.ilike(like), Document.numero.ilike(like), Document.categorie.ilike(like),
                             Personne.societe.ilike(like), Personne.entreprise.has(Entreprise.nom.ilike(like))))
        return q.order_by(Document.date_expiration.asc(), Document.id)

    @app.route("/documents")
    @app.route("/documents/<type_doc>")
    @lecture
    def documents(type_doc="tous"):
        type_doc = request.args.get("type") or type_doc
        type_doc_ou_404(type_doc)
        page = requete_documents(type_doc).paginate(page=args_page(), per_page=PAR_PAGE, error_out=False)
        t = type_doc if type_doc in TYPES_DOCUMENT else None
        return render_template("documents.html", page=page, type_doc=type_doc, stats=stats_documents(t, filtre_entreprise()),
                               ent=filtre_entreprise(), barre_entreprises=barre_entreprises(),
                               nb_type={k: stats_documents(k)["total"] for k in TYPES_DOCUMENT},
                               module=SOUS_MODULES["documents"])

    @app.route("/documents/export")
    @app.route("/documents/<type_doc>/export")
    @lecture
    def documents_export(type_doc="tous"):
        type_doc = request.args.get("type") or type_doc
        type_doc_ou_404(type_doc)
        s = seuil_docs()
        etats = {"ok": "Valide", "alerte": "À renouveler", "critique": "À renouveler d'urgence", "expire": "Expiré",
                 "remplace": "Remplacé"}
        lignes = [[d.personne.nom, d.personne.entreprise_nom, d.type_libelle, d.numero, d.categorie, d.pays, d.date_delivrance,
                   d.date_expiration, d.jours_restants, etats[d.niveau(s)], RENOUVELLEMENT.get(d.renouvellement, ""),
                   d.renouvellement_note, d.cout] for d in requete_documents(type_doc)]
        return exporter_excel("visas_cartes_sejour", "Visas et cartes de séjour", [
            "Personne", "Entreprise", "Type", "Numéro", "Catégorie", "Pays", "Début", "Fin", "Jours restants",
            "État", "Renouvellement", "Note", "Coût"], lignes, formats={6: "date", 7: "date", 12: "fcfa"},
            largeurs=[28, 18, 16, 16, 22, 12, 12, 12, 10, 22, 22, 32, 14], total_col=12)

    def formulaire_document(type_doc, d=None, renouveler=None):
        champs = F.champs_document(options_personnes)
        lib = TYPES_DOCUMENT[type_doc]
        if request.method == "POST":
            val, err, f = F.lire(champs)
            if val.get("date_delivrance") and val.get("date_expiration") and val["date_expiration"] < val["date_delivrance"]:
                err["date_expiration"] = "La date d'expiration doit suivre la date de délivrance."
            pieces, e = lire_pieces()
            if e:
                err["pieces"] = e
            if not err:
                nouveau = d is None
                if nouveau:
                    d = Document(type_doc=type_doc, cree_par_id=current_user.id)
                    db.session.add(d)
                F.appliquer(champs, d, val)
                d.renouvellement = val.get("renouvellement") or ""
                db.session.flush()
                if nouveau:
                    # Le nouveau document remplace les plus anciens du même type pour cette personne
                    anciens = Document.query.filter(Document.personne_id == d.personne_id,
                                                    Document.type_doc == type_doc, Document.id != d.id,
                                                    Document.remplace.is_(False),
                                                    Document.date_expiration <= d.date_expiration).all()
                    for a in anciens:
                        a.remplace = True
                        a.renouvellement = "obtenu"
                rattacher(pieces, "document", d.id)
                journaliser(f"{lib} {'enregistré' if nouveau else 'modifié'}", d.personne.nom,
                            f"expire le {d.date_expiration:%d/%m/%Y}")
                db.session.commit()
                flash(f"{lib} de {d.personne.nom} enregistré{'e' if type_doc == 'carte_sejour' else ''}.", "succes")
                return redirect(url_for("document_fiche", did=d.id))
        else:
            err = {}
            if renouveler is not None:
                f = F.depuis_objet(champs, None, personne_id=renouveler.personne_id, categorie=renouveler.categorie or "",
                                   pays=renouveler.pays or "", date_delivrance=aujourdhui().strftime("%Y-%m-%d"))
            else:
                f = F.depuis_objet(champs, d)
                if d is None and request.args.get("personne", "").isdigit():
                    f["personne_id"] = request.args["personne"]
        titre = (f"Renouveler : {lib.lower()} de {renouveler.personne.nom}" if renouveler else
                 f"Modifier {lib.lower()}" if d else f"Nouveau{'lle' if type_doc == 'carte_sejour' else ''} {lib.lower()}")
        return render_template("formulaire.html", champs=champs, f=f, err=err, objet=d, titre=titre, pieces_form=True,
                               sous_module="documents",
                               aide=("Saisissez le nouveau document : l'ancien passera automatiquement à « remplacé »."
                                     if renouveler else None),
                               ariane=[("Visas et cartes de séjour", url_for("documents"))],
                               retour=url_for("document_fiche", did=(d or renouveler).id) if (d or renouveler)
                               else url_for("documents"))

    @app.route("/documents/importer", methods=["GET", "POST"])
    @gestion
    def documents_importer():
        """Import du fichier Excel de suivi : aperçu d'abord, enregistrement ensuite (rien n'est deviné)."""
        import json
        import import_excel as IX
        entreprises_opt = options_entreprises()
        ent_id = request.values.get("entreprise_id", "")
        nouvelle = (request.values.get("nouvelle_entreprise") or "").strip()[:160]
        if request.method == "GET":
            return render_template("documents_importer.html", lignes=None, entreprises=entreprises_opt,
                                   ent_id=ent_id or (str(filtre_entreprise().id) if filtre_entreprise() else ""),
                                   nouvelle=nouvelle, module=SOUS_MODULES["documents"])
        if request.form.get("action") == "analyser":
            f = request.files.get("fichier")
            if not f or not f.filename:
                flash("Choisissez le fichier Excel à importer.", "erreur")
                return redirect(request.path)
            if not ent_id and not nouvelle:
                flash("Choisissez l'entreprise de ce personnel, ou indiquez le nom d'une nouvelle entreprise.", "erreur")
                return redirect(request.path)
            lignes, err = IX.analyser(f.stream)
            if err:
                flash(err, "erreur")
                return redirect(request.path)
            # Comparaison avec ce qui existe déjà
            pers = {IX.cle_nom(p.nom): p for p in Personne.query.options(selectinload(Personne.documents))}
            for l in lignes:
                p = pers.get(IX.cle_nom(l["nom"]))
                l["existe"] = bool(p)
                l["doublon"] = bool(p and l["expiration"] and any(
                    d.type_doc == l["type_doc"] and d.date_expiration.isoformat() == l["expiration"] for d in p.documents))
            return render_template("documents_importer.html", lignes=lignes, donnees=json.dumps(lignes, ensure_ascii=False),
                                   entreprises=entreprises_opt, ent_id=ent_id, nouvelle=nouvelle, fichier=f.filename,
                                   module=SOUS_MODULES["documents"])
        # Confirmation
        try:
            lignes = json.loads(request.form.get("donnees") or "[]")
        except ValueError:
            lignes = []
        choisies = {x for x in request.form.getlist("ligne")}
        if nouvelle:
            ent = Entreprise.query.filter(func.lower(Entreprise.nom) == nouvelle.lower()).first()
            if not ent:
                ent = Entreprise(nom=nouvelle, type_entreprise="groupe")
                db.session.add(ent)
                db.session.flush()
                journaliser("Entreprise créée", ent.nom, "import Excel")
        else:
            ent = db.session.get(Entreprise, int(ent_id)) if ent_id.isdigit() else None
        if not ent:
            flash("Entreprise introuvable : recommencez l'import.", "erreur")
            return redirect(request.path)
        nb_p, nb_d, ignores = importer_lignes(lignes, ent, current_user.id, choisies)
        journaliser("Import Excel visas / cartes de séjour", ent.nom,
                    f"{nb_p} personne(s) créée(s), {nb_d} document(s), {ignores} ligne(s) ignorée(s)")
        db.session.commit()
        flash(f"Import terminé pour {ent.nom} : {nb_p} personne(s) ajoutée(s), {nb_d} visa(s) / carte(s) enregistré(s)"
              + (f", {ignores} ligne(s) ignorée(s) (doublon ou incomplète)" if ignores else "") + ".", "succes")
        return redirect(url_for("documents", entreprise=ent.id))

    @app.route("/documents/<type_doc>/nouveau", methods=["GET", "POST"])
    @gestion
    def document_nouveau(type_doc):
        return formulaire_document(type_doc_ou_404(type_doc))

    @app.route("/document/<int:did>")
    @lecture
    def document_fiche(did):
        d = ou_404(Document, did)
        historique = Document.query.filter(Document.personne_id == d.personne_id, Document.type_doc == d.type_doc) \
            .order_by(Document.date_expiration.desc()).all()
        return render_template("document_fiche.html", d=d, historique=historique, pieces=pieces_de("document", d.id),
                               module=SOUS_MODULES["documents"])

    @app.route("/document/<int:did>/modifier", methods=["GET", "POST"])
    @gestion
    def document_modifier(did):
        d = ou_404(Document, did)
        return formulaire_document(d.type_doc, d)

    @app.route("/document/<int:did>/renouveler", methods=["GET", "POST"])
    @gestion
    def document_renouveler(did):
        d = ou_404(Document, did)
        return formulaire_document(d.type_doc, renouveler=d)

    @app.route("/document/<int:did>/demarche", methods=["POST"])
    @gestion
    def document_demarche(did):
        """Mise à jour rapide de l'état du renouvellement (depuis la liste ou la fiche)."""
        d = ou_404(Document, did)
        etat = request.form.get("renouvellement", "")
        if etat not in RENOUVELLEMENT:
            abort(400)
        d.renouvellement = etat
        note = (request.form.get("note") or "").strip()[:255]
        if note and note != d.renouvellement_note:
            d.renouvellement_note, d.note_le, d.note_par_id = note, now(), current_user.id
        journaliser("Renouvellement mis à jour", f"{d.type_libelle} · {d.personne.nom}", RENOUVELLEMENT[etat])
        db.session.commit()
        flash(f"Renouvellement : {RENOUVELLEMENT[etat].lower()}.", "succes")
        return redirect(request.form.get("retour") if (request.form.get("retour") or "").startswith("/")
                        else url_for("document_fiche", did=d.id))

    @app.route("/document/<int:did>/note", methods=["POST"])
    @gestion
    def document_note(did):
        """Note libre à côté d'un visa / d'une carte (ex. pourquoi il est expiré, où en est le dossier)."""
        d = ou_404(Document, did)
        note = re.sub(r"\s+", " ", request.form.get("note") or "").strip()[:255]
        if note != (d.renouvellement_note or ""):
            d.renouvellement_note = note or None
            d.note_le, d.note_par_id = (now(), current_user.id) if note else (None, None)
            journaliser("Note sur document", f"{d.type_libelle} · {d.personne.nom}", note or "note effacée")
            db.session.commit()
            flash(f"Note {'enregistrée' if note else 'effacée'} pour {d.personne.nom}.", "succes")
        retour = request.form.get("retour") or ""
        return redirect(retour if retour.startswith("/") and not retour.startswith("//")
                        else url_for("document_fiche", did=d.id))

    @app.route("/document/<int:did>/supprimer", methods=["POST"])
    @gestion
    def document_supprimer(did):
        d = ou_404(Document, did)
        type_doc, nom = d.type_doc, d.personne.nom
        supprimer_pieces("document", d.id)
        db.session.delete(d)
        journaliser(f"{TYPES_DOCUMENT[type_doc]} supprimé", nom)
        db.session.commit()
        flash("Document supprimé.", "succes")
        return redirect(url_for("documents"))

    # ---------------- Billets d'avion ---------------- #

    def requete_billets():
        q = Billet.query.options(selectinload(Billet.personne)).join(Personne)
        quand = request.args.get("quand", "a_venir")
        if quand == "a_venir":
            q = q.filter(Billet.date_depart >= aujourdhui(), Billet.statut != "annule")
        elif quand == "passes":
            q = q.filter(Billet.date_depart < aujourdhui())
        if request.args.get("motif") in MOTIFS_BILLET:
            q = q.filter(Billet.motif == request.args["motif"])
        if (request.args.get("annee") or "").isdigit():
            a = int(request.args["annee"])
            q = q.filter(Billet.date_depart >= date(a, 1, 1), Billet.date_depart <= date(a, 12, 31))
        if (request.args.get("personne") or "").isdigit():
            q = q.filter(Billet.personne_id == int(request.args["personne"]))
        if request.args.get("agence"):
            q = q.filter(Billet.agence == request.args["agence"])
        if request.args.get("type") in TYPES_DEPENSE_VOYAGE:
            q = q.filter(Billet.type_depense == request.args["type"])
        if request.args.get("paiement") == "non_regle":
            q = q.filter(or_(Billet.paye.is_(False), Billet.paye.is_(None)))
        elif request.args.get("paiement") == "regle":
            q = q.filter(Billet.paye.is_(True))
        r = recherche()
        if r:
            like = f"%{r}%"
            q = q.filter(or_(Personne.nom.ilike(like), Billet.arrivee.ilike(like), Billet.depart.ilike(like),
                             Billet.compagnie.ilike(like), Billet.reservation.ilike(like), Billet.bon_od.ilike(like),
                             Billet.notes.ilike(like)))
        return q.order_by(Billet.date_depart.asc() if quand == "a_venir" else Billet.date_depart.desc(), Billet.id)

    @app.route("/billets")
    @lecture
    def billets():
        q = requete_billets()
        total = sum(b.montant or 0 for b in q if b.statut != "annule")
        page = q.paginate(page=args_page(), per_page=PAR_PAGE, error_out=False)
        annees = sorted({b.date_depart.year for b in Billet.query.with_entities(Billet.date_depart)}
                        | {aujourdhui().year}, reverse=True)
        agences = [a for (a,) in db.session.query(Billet.agence).filter(Billet.agence.isnot(None)).distinct().order_by(Billet.agence)]
        return render_template("billets.html", page=page, total=total, annees=annees, agences=agences,
                               module=SOUS_MODULES["billets"])

    @app.route("/billets/export")
    @lecture
    def billets_export():
        lignes = [[b.personne.nom, b.personne.entreprise_nom, TYPES_DEPENSE_VOYAGE.get(b.type_depense, b.type_depense),
                   MOTIFS_BILLET.get(b.motif, b.motif), b.depart, b.arrivee,
                   b.date_depart, b.date_retour, b.compagnie, b.agence, b.reservation, b.bon_od,
                   STATUTS_BILLET.get(b.statut, b.statut), {True: "Réglé", False: "Non réglé"}.get(b.paye, ""), b.montant]
                  for b in requete_billets()]
        return exporter_excel("billets", "Billets d'avion", [
            "Voyageur", "Entreprise", "Type", "Motif", "Départ", "Destination", "Date", "Date de retour", "Compagnie",
            "Agence", "Référence", "Bon OD", "Statut", "Paiement", "Montant"], lignes, formats={6: "date", 7: "date", 14: "fcfa"},
            largeurs=[26, 16, 14, 14, 12, 16, 12, 12, 18, 12, 14, 16, 12, 11, 14], total_col=14)

    def formulaire_billet(b=None):
        champs = F.champs_billet(options_personnes)
        if request.method == "POST":
            val, err, f = F.lire(champs)
            if val.get("date_retour") and val.get("date_depart") and val["date_retour"] < val["date_depart"]:
                err["date_retour"] = "Le retour ne peut pas précéder le départ."
            pieces, e = lire_pieces()
            if e:
                err["pieces"] = e
            if not err:
                nouveau = b is None
                if nouveau:
                    b = Billet(cree_par_id=current_user.id)
                    db.session.add(b)
                F.appliquer(champs, b, val)
                b.paye = {"1": True, "0": False}.get(str(val.get("paye") or ""))
                b.type_depense = b.type_depense or "billet"
                db.session.flush()
                rattacher(pieces, "billet", b.id)
                journaliser(f"Billet {'enregistré' if nouveau else 'modifié'}", b.personne.nom,
                            f"{b.trajet} le {b.date_depart:%d/%m/%Y}")
                db.session.commit()
                flash(f"Billet de {b.personne.nom} enregistré.", "succes")
                return redirect(url_for("billet_fiche", bid=b.id))
        else:
            f, err = F.depuis_objet(champs, b), {}
            f["paye"] = {True: "1", False: "0"}.get(b.paye, "") if b else ""
            if b is None and request.args.get("personne", "").isdigit():
                f["personne_id"] = request.args["personne"]
        compagnies = [c for (c,) in db.session.query(Billet.compagnie).filter(Billet.compagnie.isnot(None))
                      .distinct().order_by(Billet.compagnie)]
        return render_template("formulaire.html", champs=champs, f=f, err=err, objet=b, pieces_form=True,
                               titre="Modifier le billet" if b else "Nouveau billet d'avion",
                               listes={"compagnies": compagnies or ["Air France", "Brussels Airlines", "Ethiopian Airlines",
                                                                    "Turkish Airlines", "Emirates", "Royal Air Maroc",
                                                                    "Camair-Co", "ASKY"],
                                       "agences": [a for (a,) in db.session.query(Billet.agence).filter(Billet.agence.isnot(None))
                                                   .distinct().order_by(Billet.agence)] or ["HARIOM", "BLUEBERRY", "SATGURU"]},
                               ariane=[("Billets d'avion", url_for("billets"))],
                               retour=url_for("billet_fiche", bid=b.id) if b else url_for("billets"))

    @app.route("/billets/nouveau", methods=["GET", "POST"])
    @gestion
    def billet_nouveau():
        return formulaire_billet()

    @app.route("/billet/<int:bid>")
    @lecture
    def billet_fiche(bid):
        b = ou_404(Billet, bid)
        return render_template("billet_fiche.html", b=b, pieces=pieces_de("billet", b.id),
                               module=SOUS_MODULES["billets"])

    @app.route("/billet/<int:bid>/modifier", methods=["GET", "POST"])
    @gestion
    def billet_modifier(bid):
        return formulaire_billet(ou_404(Billet, bid))

    @app.route("/billet/<int:bid>/supprimer", methods=["POST"])
    @gestion
    def billet_supprimer(bid):
        b = ou_404(Billet, bid)
        supprimer_pieces("billet", b.id)
        journaliser("Billet supprimé", b.personne.nom, b.trajet)
        db.session.delete(b)
        db.session.commit()
        flash("Billet supprimé.", "succes")
        return redirect(url_for("billets"))

    # ---------------- Logements ---------------- #

    @app.route("/logements")
    @lecture
    def logements():
        q = Logement.query.options(selectinload(Logement.occupants), selectinload(Logement.loyers),
                                   selectinload(Logement.reparations))
        if request.args.get("statut") != "tous":
            q = q.filter(Logement.actif.is_(request.args.get("statut") != "inactifs"))
        if request.args.get("ville"):
            q = q.filter(Logement.ville == request.args["ville"])
        if request.args.get("batiment"):
            q = q.filter(Logement.batiment == request.args["batiment"])
        r = recherche()
        if r:
            like = f"%{r}%"
            q = q.filter(or_(Logement.nom.ilike(like), Logement.quartier.ilike(like), Logement.bailleur.ilike(like),
                             Logement.adresse.ilike(like), Logement.batiment.ilike(like), Logement.numero.ilike(like),
                             Logement.residents.ilike(like)))
        liste = q.order_by(Logement.ville, Logement.batiment, Logement.numero, Logement.nom).all()
        batiments = sorted(b for (b,) in db.session.query(Logement.batiment).filter(Logement.batiment.isnot(None)).distinct())
        # Synthèse du groupe et par ville (logements loués uniquement, sans tenir compte des filtres)
        loues = Logement.query.filter(Logement.actif.is_(True)).all()
        par_ville = {}
        for l in loues:
            v = par_ville.setdefault(l.ville or "Ville non précisée", {"nb": 0, "loyer": 0, "charges": 0, "total": 0,
                                                                      "caution": 0, "nb_caution": 0})
            v["nb"] += 1
            v["loyer"] += l.loyer_hors_charges
            v["charges"] += l.charges_mensuelles
            v["total"] += l.mensuel_total
            if l.caution:
                v["caution"] += l.caution
                v["nb_caution"] += 1
        villes = sorted(par_ville.items(), key=lambda kv: (kv[0] == "Ville non précisée", -kv[1]["nb"], kv[0]))
        groupe = {k: sum(v[k] for v in par_ville.values()) for k in ("nb", "loyer", "charges", "total", "caution", "nb_caution")}
        return render_template("logements.html", liste=liste, batiments=batiments, villes=villes, groupe=groupe,
                               separees=request.args.get("charges") == "separees",
                               noms_villes=sorted({l.ville for l in loues if l.ville}))

    def formulaire_logement(l=None):
        champs = F.champs_logement()
        if l is not None:
            champs.append(F.C("actif", "Logement toujours loué par l'entreprise", "case"))
        if request.method == "POST":
            val, err, f = F.lire(champs)
            if val.get("bail_debut") and val.get("bail_fin") and val["bail_fin"] < val["bail_debut"]:
                err["bail_fin"] = "La fin de la période doit suivre son début."
            if not val.get("nom"):
                if val.get("batiment") and val.get("numero"):
                    val["nom"] = f"{val['batiment']} — {val['numero']}"[:120]
                else:
                    err["nom"] = "Indiquez le bâtiment et le n° d'appartement, ou un nom de logement."
            if val.get("charges_mode") == "en_sus" and not val.get("charges"):
                err["charges"] = "Indiquez le montant des charges communes payées en plus du loyer."
            if val.get("loyer") and not val.get("loyers_suivis_depuis"):
                val["loyers_suivis_depuis"] = aujourdhui().replace(day=1)
            if not err:
                nouveau = l is None
                if nouveau:
                    l = Logement()
                    db.session.add(l)
                F.appliquer(champs, l, val)
                l.jour_echeance = val.get("jour_echeance") or 5
                l.charges_mode = val.get("charges_mode") or "aucune"
                if l.charges_mode == "aucune":
                    l.charges = None
                l.periodicite = val.get("periodicite") or 1
                db.session.flush()
                journaliser(f"Logement {'créé' if nouveau else 'modifié'}", l.nom)
                db.session.commit()
                flash(f"Logement « {l.nom} » enregistré.", "succes")
                return redirect(url_for("logement_fiche", lid=l.id))
        else:
            f, err = F.depuis_objet(champs, l), {}
            if l is None:
                f["loyers_suivis_depuis"] = aujourdhui().strftime("%Y-%m")
        batiments = [b for (b,) in db.session.query(Logement.batiment).filter(Logement.batiment.isnot(None)).distinct()]
        modes = MODES_PAIEMENT + ["Versement bancaire"]
        return render_template("formulaire.html", champs=champs, f=f, err=err, objet=l,
                               listes={"batiments": batiments, "modes": modes},
                               titre="Modifier le logement" if l else "Nouveau logement",
                               ariane=[("Logements", url_for("logements"))],
                               retour=url_for("logement_fiche", lid=l.id) if l else url_for("logements"))

    @app.route("/logements/nouveau", methods=["GET", "POST"])
    @gestion
    def logement_nouveau():
        return formulaire_logement()

    @app.route("/logement/<int:lid>/modifier", methods=["GET", "POST"])
    @gestion
    def logement_modifier(lid):
        return formulaire_logement(ou_404(Logement, lid))

    @app.route("/logement/<int:lid>/supprimer", methods=["POST"])
    @gestion
    def logement_supprimer(lid):
        """Supprime un appartement avec ses loyers, factures, réparations et pièces jointes."""
        l = ou_404(Logement, lid)
        nom = l.libelle
        if request.form.get("confirmation", "").strip().upper() != "SUPPRIMER":
            flash("Tapez SUPPRIMER pour confirmer la suppression.", "erreur")
            return redirect(url_for("logement_fiche", lid=l.id) + "#supprimer")
        nb = (len(l.loyers), len(l.factures), len(l.reparations))
        for x in l.loyers:
            supprimer_pieces("loyer", x.id)
        for x in l.factures:
            supprimer_pieces("facture", x.id)
        for x in l.reparations:
            supprimer_pieces("reparation", x.id)
        supprimer_pieces("logement", l.id)
        for p in l.occupants:
            p.logement_id = None
        User.query.filter_by(logement_id=l.id).update({"logement_id": None})
        db.session.delete(l)
        journaliser("Logement supprimé", nom, f"{nb[0]} loyer(s), {nb[1]} facture(s), {nb[2]} réparation(s)")
        db.session.commit()
        flash(f"{nom} a été supprimé.", "succes")
        return redirect(url_for("logements"))

    @app.route("/logement/<int:lid>/periode-payee", methods=["GET", "POST"])
    @gestion
    def logement_periode_payee(lid):
        """Enregistre le paiement d'une période : elle devient la période en cours."""
        l = ou_404(Logement, lid)
        d0, f0 = l.periode_suivante()
        champs = [F.C("debut", "Période payée : début", "date", requis=True),
                  F.C("fin", "Période payée : fin", "date", requis=True),
                  F.C("montant", "Montant payé", "montant", requis=True),
                  F.C("date_paiement", "Payé le", "date", requis=True),
                  F.C("mode_paiement", "Mode de paiement", max_long=60, liste="modes"),
                  F.C("reference", "Référence (reçu, virement…)", max_long=80)]
        if request.method == "POST":
            val, err, f = F.lire(champs)
            if val.get("debut") and val.get("fin") and val["fin"] < val["debut"]:
                err["fin"] = "La fin doit suivre le début."
            pieces, e = lire_pieces()
            if e:
                err["pieces"] = e
            if not err:
                d, fn = val["debut"], val["fin"]
                nb_mois = max(1, round(((fn - d).days + 1) / 30.4))
                x = None
                if not Loyer.query.filter_by(logement_id=l.id, periode_debut=d.replace(day=1)).first():
                    x = Loyer(logement_id=l.id, periode_debut=d.replace(day=1), du=d, au=fn, mois=nb_mois, montant=val["montant"],
                              date_paiement=val["date_paiement"], mode_paiement=val.get("mode_paiement"),
                              reference=val.get("reference"),
                              montant_charges=(l.charges_en_sus * nb_mois) or None, cree_par_id=current_user.id)
                    db.session.add(x)
                    db.session.flush()
                    rattacher(pieces, "loyer", x.id)
                if not l.bail_fin or fn >= l.bail_fin:          # un paiement plus ancien n'avance pas la période en cours
                    l.bail_debut, l.bail_fin = d, fn
                    if val.get("mode_paiement"):
                        l.mode_paiement = val["mode_paiement"]
                if not l.loyers_suivis_depuis or d.replace(day=1) < l.loyers_suivis_depuis:
                    l.loyers_suivis_depuis = d.replace(day=1)
                journaliser("Période de loyer payée", l.libelle,
                            f"{d:%d/%m/%Y} → {fn:%d/%m/%Y} · {_milliers(val['montant'])} FCFA")
                db.session.commit()
                flash(f"Paiement enregistré : {l.libelle}, période du {d:%d/%m/%Y} au {fn:%d/%m/%Y}."
                      if x else "Cette période était déjà dans l'historique : la période en cours a été mise à jour.", "succes")
                return redirect(url_for("logement_fiche", lid=l.id))
        else:
            err = {}
            f = {"debut": d0.isoformat() if d0 else "", "fin": f0.isoformat() if f0 else "",
                 "montant": _milliers(l.montant_a_payer) if l.montant_a_payer else "",
                 "date_paiement": aujourdhui().isoformat(), "mode_paiement": l.mode_paiement or "", "reference": ""}
        return render_template("formulaire.html", champs=champs, f=f, err=err, objet=None, pieces_form=True,
                               listes={"modes": MODES_PAIEMENT + ["Versement bancaire"]},
                               titre=f"Paiement du loyer — {l.libelle}", bouton="Enregistrer le paiement",
                               aide="La période saisie est ajoutée à l'historique ; si c'est la plus récente, elle devient la période en cours.",
                               ariane=[("Logements", url_for("logements")), (l.libelle, url_for("logement_fiche", lid=l.id))],
                               retour=url_for("logement_fiche", lid=l.id))

    @app.route("/logement/<int:lid>")
    @lecture
    def logement_fiche(lid):
        l = ou_404(Logement, lid)
        debut_an = aujourdhui().replace(month=1, day=1)
        couts = dict(
            loyers=sum(x.montant for x in l.loyers if (x.date_paiement or x.du or x.periode_debut) >= debut_an),
            electricite=sum(x.montant for x in l.factures if x.type_energie == "electricite" and x.periode >= debut_an),
            eau=sum(x.montant for x in l.factures if x.type_energie == "eau" and x.periode >= debut_an),
            reparations=sum(x.cout or 0 for x in l.reparations if x.signale_le.date() >= debut_an),
        )
        return render_template("logement_fiche.html", l=l, couts=couts, dus=l.echeances_dues(),
                               prochaine=l.prochaine_echeance(), pieces=pieces_de("logement", l.id),
                               comptes=User.query.filter_by(logement_id=l.id, actif=True).all())

    # ---------------- Loyers ---------------- #

    @app.route("/loyers")
    @lecture
    def loyers():
        onglet = request.args.get("onglet", "suivi")
        q = Loyer.query.options(selectinload(Loyer.logement), selectinload(Loyer.cree_par))
        if (request.args.get("logement") or "").isdigit():
            q = q.filter(Loyer.logement_id == int(request.args["logement"]))
        page = q.order_by(Loyer.date_paiement.desc().nullslast(), Loyer.id.desc()) \
            .paginate(page=args_page(), per_page=PAR_PAGE, error_out=False)
        debut_an = aujourdhui().replace(month=1, day=1)
        paye_an = db.session.query(func.coalesce(func.sum(Loyer.montant), 0)).filter(Loyer.date_paiement >= debut_an).scalar()
        return render_template("loyers.html", onglet=onglet, dus=loyers_dus(), a_venir=loyers_a_venir(45), page=page,
                               paye_an=paye_an, logements=options_logements(tous=True), module=SOUS_MODULES["loyers"])

    @app.route("/loyers/export")
    @lecture
    def loyers_export():
        lignes = [[x.logement.nom, x.logement.quartier, x.logement.bailleur, periode_libelle(x.periode_debut, x.mois),
                   x.montant, x.montant_charges, x.date_paiement, x.mode_paiement, x.reference, x.cree_par.nom if x.cree_par else ""]
                  for x in Loyer.query.options(selectinload(Loyer.logement)).order_by(Loyer.date_paiement.desc().nullslast())]
        return exporter_excel("loyers", "Loyers payés", [
            "Logement", "Quartier", "Bailleur", "Période", "Montant total", "dont charges communes", "Payé le", "Mode",
            "Référence", "Saisi par"],
            lignes, formats={4: "fcfa", 5: "fcfa", 6: "date"}, largeurs=[28, 18, 24, 24, 16, 16, 12, 14, 18, 20], total_col=4)

    @app.route("/loyers/payer", methods=["GET", "POST"])
    @gestion
    def loyer_payer():
        champs = F.champs_loyer(options_logements)
        if request.method == "POST":
            val, err, f = F.lire(champs)
            l = db.session.get(Logement, val["logement_id"]) if val.get("logement_id") else None
            if l and val.get("periode_debut"):
                if Loyer.query.filter_by(logement_id=l.id, periode_debut=val["periode_debut"]).first():
                    err["periode_debut"] = "Cette échéance est déjà enregistrée comme payée pour ce logement."
            if val.get("montant_charges") and val.get("montant") and val["montant_charges"] > val["montant"]:
                err["montant_charges"] = "Les charges ne peuvent pas dépasser le montant total payé."
            pieces, e = lire_pieces()
            if e:
                err["pieces"] = e
            if not err:
                x = Loyer(cree_par_id=current_user.id, mois=l.periodicite or 1)
                F.appliquer(champs, x, val)
                db.session.add(x)
                db.session.flush()
                rattacher(pieces, "loyer", x.id)
                if not l.loyers_suivis_depuis or x.periode_debut < l.loyers_suivis_depuis:
                    l.loyers_suivis_depuis = x.periode_debut
                journaliser("Loyer payé", l.nom, f"{periode_libelle(x.periode_debut, x.mois)} · {_milliers(x.montant)} FCFA")
                db.session.commit()
                flash(f"Paiement du loyer enregistré : {l.nom}, {periode_libelle(x.periode_debut, x.mois)}.", "succes")
                return redirect(request.args.get("retour") if (request.args.get("retour") or "").startswith("/")
                                else url_for("loyers"))
        else:
            err = {}
            f = F.depuis_objet(champs, None, date_paiement=aujourdhui().strftime("%Y-%m-%d"))
            lid = request.args.get("logement", "")
            if lid.isdigit() and (l := db.session.get(Logement, int(lid))):
                f["logement_id"] = lid
                f["montant"] = _milliers(l.montant_echeance) if l.loyer else ""
                if l.charges_en_sus:
                    f["montant_charges"] = _milliers(l.charges_en_sus * (l.periodicite or 1))
                p = request.args.get("periode") or ((l.echeances_dues() or [None])[0] or l.prochaine_echeance() or [None])[0]
                if isinstance(p, date):
                    p = p.strftime("%Y-%m")
                f["periode_debut"] = p or ""
        return render_template("formulaire.html", champs=champs, f=f, err=err, objet=None, pieces_form=True,
                               titre="Enregistrer un paiement de loyer", bouton="Enregistrer le paiement",
                               aide="Pour un loyer trimestriel ou annuel, indiquez le premier mois de la période payée.",
                               ariane=[("Loyers", url_for("loyers"))], retour=url_for("loyers"))

    def recaler_periode(l):
        """La période en cours suit le paiement le plus récent de l'historique (s'il y en a)."""
        dernier = max((p for p in l.loyers if p.du and p.au), key=lambda p: p.au, default=None)
        if dernier:
            l.bail_debut, l.bail_fin = dernier.du, dernier.au

    @app.route("/loyer/<int:xid>/modifier", methods=["GET", "POST"])
    @gestion
    def loyer_modifier(xid):
        x = ou_404(Loyer, xid)
        l = x.logement
        champs = [F.C("du", "Période payée : début", "date", requis=True),
                  F.C("au", "Période payée : fin", "date", requis=True),
                  F.C("montant", "Montant payé", "montant", requis=True),
                  F.C("date_paiement", "Payé le", "date"),
                  F.C("mode_paiement", "Mode de paiement", max_long=60, liste="modes"),
                  F.C("reference", "Référence (reçu, virement…)", max_long=80),
                  F.C("notes", "Notes", max_long=255)]
        if request.method == "POST":
            val, err, f = F.lire(champs)
            if val.get("du") and val.get("au") and val["au"] < val["du"]:
                err["au"] = "La fin doit suivre le début."
            if val.get("du"):
                autre = Loyer.query.filter(Loyer.logement_id == l.id, Loyer.periode_debut == val["du"].replace(day=1),
                                           Loyer.id != x.id).first()
                if autre:
                    err["du"] = "Un autre paiement de l'historique commence déjà ce mois-ci."
            pieces, e = lire_pieces()
            if e:
                err["pieces"] = e
            if not err:
                for k in ("du", "au", "montant", "date_paiement", "mode_paiement", "reference", "notes"):
                    setattr(x, k, val.get(k) or None)
                x.periode_debut = x.du.replace(day=1)
                x.mois = max(1, round(((x.au - x.du).days + 1) / 30.4))
                rattacher(pieces, "loyer", x.id)
                db.session.flush()
                db.session.expire(l, ["loyers"])
                recaler_periode(l)
                journaliser("Paiement de loyer modifié", l.libelle, f"{x.periode_texte} · {_milliers(x.montant)} FCFA")
                db.session.commit()
                flash("Paiement modifié.", "succes")
                return redirect(url_for("logement_fiche", lid=l.id) + "#historique")
        else:
            err = {}
            f = {"du": (x.du or x.periode_debut).isoformat(),
                 "au": (x.au or (x.periode_fin - timedelta(days=1))).isoformat(),
                 "montant": _milliers(x.montant), "date_paiement": x.date_paiement.isoformat() if x.date_paiement else "",
                 "mode_paiement": x.mode_paiement or "", "reference": x.reference or "", "notes": x.notes or ""}
        return render_template("formulaire.html", champs=champs, f=f, err=err, objet=x, pieces_form=True,
                               listes={"modes": MODES_PAIEMENT + ["Versement bancaire"]},
                               titre=f"Modifier un paiement — {l.libelle}", bouton="Enregistrer",
                               ariane=[("Logements", url_for("logements")), (l.libelle, url_for("logement_fiche", lid=l.id))],
                               retour=url_for("logement_fiche", lid=l.id) + "#historique")

    @app.route("/logement/<int:lid>/paiements/export")
    @lecture
    def logement_paiements_export(lid):
        l = ou_404(Logement, lid)
        lignes = [[x.du or x.periode_debut, x.au or (x.periode_fin - timedelta(days=1)), x.montant, x.montant_charges,
                   x.date_paiement, x.mode_paiement, x.reference, x.notes, x.cree_par.nom if x.cree_par else ""]
                  for x in sorted(l.loyers, key=lambda p: p.du or p.periode_debut, reverse=True)]
        return exporter_excel(f"paiements_logement_{l.id}", f"Paiements {l.libelle}"[:31], [
            "Du", "Au", "Montant payé", "dont charges communes", "Payé le", "Mode", "Référence", "Notes", "Saisi par"],
            lignes, formats={0: "date", 1: "date", 2: "fcfa", 3: "fcfa", 4: "date"},
            largeurs=[12, 12, 16, 16, 12, 18, 18, 40, 18], total_col=2)

    @app.route("/loyer/<int:xid>/supprimer", methods=["POST"])
    @gestion
    def loyer_supprimer(xid):
        x = ou_404(Loyer, xid)
        l = x.logement
        supprimer_pieces("loyer", x.id)
        journaliser("Paiement de loyer supprimé", l.libelle, x.periode_texte)
        db.session.delete(x)
        db.session.flush()
        db.session.expire(l, ["loyers"])
        recaler_periode(l)
        db.session.commit()
        flash("Paiement supprimé de l'historique.", "succes")

        return redirect(request.referrer if (request.referrer or "").startswith(request.host_url) else url_for("loyers"))

    @app.route("/loyer/<int:xid>/pieces")
    @lecture
    def loyer_pieces(xid):
        x = ou_404(Loyer, xid)
        p = pieces_de("loyer", x.id)
        if not p:
            abort(404)
        return redirect(url_for("piece_voir", pid=p[0].id))

    # ---------------- Factures d'électricité et d'eau ---------------- #

    def type_energie_ou_404(t):
        if t not in TYPES_ENERGIE:
            abort(404)
        return t

    def requete_factures(type_energie):
        q = FactureEnergie.query.options(selectinload(FactureEnergie.logement)).join(Logement) \
            .filter(FactureEnergie.type_energie == type_energie)
        statut = request.args.get("statut", "a_payer")
        if statut == "a_payer":
            q = q.filter(FactureEnergie.date_paiement.is_(None))
        elif statut == "retard":
            q = q.filter(FactureEnergie.date_paiement.is_(None), FactureEnergie.date_echeance < aujourdhui())
        elif statut == "payees":
            q = q.filter(FactureEnergie.date_paiement.isnot(None))
        if (request.args.get("logement") or "").isdigit():
            q = q.filter(FactureEnergie.logement_id == int(request.args["logement"]))
        r = recherche()
        if r:
            like = f"%{r}%"
            q = q.filter(or_(Logement.nom.ilike(like), Logement.quartier.ilike(like), FactureEnergie.numero.ilike(like)))
        return q.order_by(FactureEnergie.periode.desc(), Logement.nom)

    @app.route("/factures/<type_energie>")
    @lecture
    def factures(type_energie):
        type_energie_ou_404(type_energie)
        q = requete_factures(type_energie)
        total = db.session.query(func.coalesce(func.sum(FactureEnergie.montant), 0)) \
            .filter(FactureEnergie.id.in_(q.with_entities(FactureEnergie.id))).scalar()
        page = q.paginate(page=args_page(), per_page=PAR_PAGE, error_out=False)
        imp = factures_impayees(type_energie).all()
        # Logements actifs sans facture saisie pour le mois dernier
        mois_dernier = mois_ajoutes(aujourdhui().replace(day=1), -1)
        avec = {lid for (lid,) in db.session.query(FactureEnergie.logement_id)
                .filter_by(type_energie=type_energie, periode=mois_dernier)}
        manquantes = [l for l in Logement.query.filter_by(actif=True).order_by(Logement.nom) if l.id not in avec]
        return render_template("factures.html", page=page, type_energie=type_energie, total=total,
                               module=SOUS_MODULES[type_energie], logements=options_logements(tous=True),
                               a_payer=sum(f.montant for f in imp),
                               en_retard=sum(1 for f in imp if f.niveau == "retard"), nb_a_payer=len(imp),
                               manquantes=manquantes, mois_dernier=mois_dernier)

    @app.route("/factures/<type_energie>/export")
    @lecture
    def factures_export(type_energie):
        type_energie_ou_404(type_energie)
        lignes = [[f.logement.nom, f.logement.quartier, mois_libelle(f.periode), f.numero,
                   float(f.consommation) if f.consommation is not None else None, f.montant, f.date_echeance,
                   f.date_paiement, {"payee": "Payée", "retard": "En retard", "a_payer": "À payer"}[f.niveau],
                   f.mode_paiement, f.reference] for f in requete_factures(type_energie)]
        lib = TYPES_ENERGIE[type_energie]
        return exporter_excel(f"factures_{type_energie}", f"Factures {lib.lower()}", [
            "Logement", "Quartier", "Mois", "N° facture", f"Consommation ({UNITES[type_energie]})", "Montant",
            "Échéance", "Payée le", "État", "Mode", "Référence"], lignes,
            formats={4: "#,##0.00", 5: "fcfa", 6: "date", 7: "date"},
            largeurs=[28, 18, 16, 16, 14, 16, 12, 12, 12, 14, 18], total_col=5)

    def formulaire_facture(type_energie, fe=None):
        champs = F.champs_facture(options_logements, type_energie)
        lib = TYPES_ENERGIE[type_energie]
        if request.method == "POST":
            val, err, f = F.lire(champs)
            if val.get("logement_id") and val.get("periode"):
                doublon = FactureEnergie.query.filter_by(logement_id=val["logement_id"], type_energie=type_energie,
                                                         periode=val["periode"])
                if fe is not None:
                    doublon = doublon.filter(FactureEnergie.id != fe.id)
                if doublon.first() and not request.form.get("confirmer_doublon"):
                    err["periode"] = ("Une facture existe déjà pour ce logement et ce mois. "
                                      "Cochez la case ci-dessous si c'est bien une seconde facture.")
            pieces, e = lire_pieces()
            if e:
                err["pieces"] = e
            if not err:
                nouveau = fe is None
                if nouveau:
                    fe = FactureEnergie(type_energie=type_energie, cree_par_id=current_user.id)
                    db.session.add(fe)
                F.appliquer(champs, fe, val)
                db.session.flush()
                rattacher(pieces, "facture", fe.id)
                journaliser(f"Facture {lib.lower()} {'enregistrée' if nouveau else 'modifiée'}", fe.logement.nom,
                            f"{mois_libelle(fe.periode)} · {_milliers(fe.montant)} FCFA")
                db.session.commit()
                flash(f"Facture {lib.lower()} enregistrée : {fe.logement.nom}, {mois_libelle(fe.periode)}.", "succes")
                return redirect(url_for("factures", type_energie=type_energie,
                                        statut="payees" if fe.payee else "a_payer"))
        else:
            err = {}
            f = F.depuis_objet(champs, fe)
            if fe is None:
                f["periode"] = mois_ajoutes(aujourdhui().replace(day=1), -1).strftime("%Y-%m")
                if (request.args.get("logement") or "").isdigit():
                    f["logement_id"] = request.args["logement"]
        return render_template("formulaire.html", champs=champs, f=f, err=err, objet=fe, pieces_form=True,
                               doublon=bool(err.get("periode") and "existe déjà" in err.get("periode", "")),
                               titre=f"Modifier la facture {lib.lower()}" if fe else f"Nouvelle facture {lib.lower()}",
                               aide=f"Fournisseur : {FOURNISSEURS[type_energie]}. Joignez la facture scannée ou photographiée.",
                               ariane=[(lib, url_for("factures", type_energie=type_energie))],
                               retour=url_for("factures", type_energie=type_energie))

    @app.route("/factures/<type_energie>/nouvelle", methods=["GET", "POST"])
    @gestion
    def facture_nouvelle(type_energie):
        return formulaire_facture(type_energie_ou_404(type_energie))

    @app.route("/facture/<int:fid>/modifier", methods=["GET", "POST"])
    @gestion
    def facture_modifier(fid):
        fe = ou_404(FactureEnergie, fid)
        return formulaire_facture(fe.type_energie, fe)

    @app.route("/facture/<int:fid>/payer", methods=["POST"])
    @gestion
    def facture_payer(fid):
        fe = ou_404(FactureEnergie, fid)
        try:
            d = F.lire_date(request.form.get("date_paiement")) or aujourdhui()
        except ValueError:
            d = aujourdhui()
        fe.date_paiement = d
        fe.mode_paiement = (request.form.get("mode_paiement") or fe.mode_paiement or "")[:30] or None
        fe.reference = (request.form.get("reference") or fe.reference or "")[:80] or None
        journaliser(f"Facture {fe.type_libelle.lower()} payée", fe.logement.nom, mois_libelle(fe.periode))
        db.session.commit()
        flash(f"Facture {fe.type_libelle.lower()} de {fe.logement.nom} marquée payée.", "succes")
        return redirect(request.referrer if (request.referrer or "").startswith(request.host_url)
                        else url_for("factures", type_energie=fe.type_energie))

    @app.route("/facture/<int:fid>/supprimer", methods=["POST"])
    @gestion
    def facture_supprimer(fid):
        fe = ou_404(FactureEnergie, fid)
        t = fe.type_energie
        supprimer_pieces("facture", fe.id)
        journaliser(f"Facture {fe.type_libelle.lower()} supprimée", fe.logement.nom, mois_libelle(fe.periode))
        db.session.delete(fe)
        db.session.commit()
        flash("Facture supprimée.", "succes")
        return redirect(url_for("factures", type_energie=t))

    @app.route("/facture/<int:fid>/piece")
    @lecture
    def facture_piece(fid):
        p = pieces_de("facture", ou_404(FactureEnergie, fid).id)
        return redirect(url_for("piece_voir", pid=p[0].id)) if p else abort(404)

    # ---------------- Réparations ---------------- #

    def requete_reparations():
        q = visibles_reparations().join(Logement)
        statut = request.args.get("statut", "ouvertes")
        if statut == "ouvertes":
            q = q.filter(Reparation.statut.in_(REPARATIONS_OUVERTES))
        elif statut in STATUTS_REPARATION:
            q = q.filter(Reparation.statut == statut)
        if request.args.get("urgence") == "urgente":
            q = q.filter(Reparation.urgence == "urgente")
        if (request.args.get("logement") or "").isdigit():
            q = q.filter(Reparation.logement_id == int(request.args["logement"]))
        if request.args.get("categorie") in CATEGORIES_REPARATION:
            q = q.filter(Reparation.categorie == request.args["categorie"])
        r = recherche()
        if r:
            like = f"%{r}%"
            q = q.filter(or_(Reparation.titre.ilike(like), Reparation.description.ilike(like),
                             Logement.nom.ilike(like), Reparation.intervenant.ilike(like)))
        return q.order_by((Reparation.urgence == "urgente").desc(), Reparation.signale_le.desc())

    @app.route("/reparations")
    @login_required
    def reparations():
        q = requete_reparations()
        page = q.paginate(page=args_page(), per_page=PAR_PAGE, error_out=False)
        base = visibles_reparations()
        compte = {s: base.filter(Reparation.statut == s).count() for s in STATUTS_REPARATION}
        cout = db.session.query(func.coalesce(func.sum(Reparation.cout), 0)) \
            .filter(Reparation.id.in_(q.with_entities(Reparation.id))).scalar()
        return render_template("reparations.html", page=page, compte=compte, cout=cout,
                               logements=options_logements(tous=True), module=SOUS_MODULES["reparations"],
                               CATEGORIES=CATEGORIES_REPARATION)

    @app.route("/reparations/export")
    @lecture
    def reparations_export():
        lignes = [[r.reference, r.logement.nom, r.titre, r.categorie, URGENCES.get(r.urgence), r.statut_libelle,
                   r.signale_le, r.signale_par.nom if r.signale_par else "", r.intervenant, r.date_intervention, r.cout,
                   r.cloturee_le, r.jours_ouverte] for r in requete_reparations()]
        return exporter_excel("reparations", "Réparations", [
            "Réf.", "Logement", "Problème", "Catégorie", "Urgence", "Statut", "Signalée le", "Signalée par",
            "Intervenant", "Intervention le", "Coût", "Clôturée le", "Jours"], lignes,
            formats={6: "dateheure", 9: "date", 10: "fcfa", 11: "dateheure"},
            largeurs=[14, 26, 36, 16, 10, 16, 16, 20, 22, 13, 14, 16, 8], total_col=10)

    @app.route("/reparations/nouvelle", methods=["GET", "POST"])
    @login_required
    def reparation_nouvelle():
        if current_user.role == "direction":
            abort(403)
        occ = current_user.occupant
        if occ and not current_user.logement_id:
            flash("Votre compte n'est rattaché à aucun logement : contactez le gestionnaire.", "erreur")
            return redirect(url_for("mon_logement"))
        champs = F.champs_reparation(None if occ else options_logements)
        if request.method == "POST":
            val, err, f = F.lire(champs)
            pieces, e = lire_pieces()
            if e:
                err["pieces"] = e
            if not err:
                r = Reparation(signale_par_id=current_user.id,
                               logement_id=current_user.logement_id if occ else val["logement_id"])
                F.appliquer(champs, r, val)
                db.session.add(r)
                db.session.flush()
                db.session.add(SuiviReparation(reparation_id=r.id, user_id=current_user.id, statut="signalee",
                                               texte="Demande signalée."))
                rattacher(pieces, "reparation", r.id)
                journaliser("Réparation signalée", r.logement.nom, r.titre)
                db.session.commit()
                flash("Demande de réparation envoyée. Le gestionnaire la voit dès maintenant.", "succes")
                return redirect(url_for("reparation_fiche", rid=r.id))
        else:
            f, err = F.depuis_objet(champs, None), {}
            if (request.args.get("logement") or "").isdigit():
                f["logement_id"] = request.args["logement"]
        return render_template("formulaire.html", champs=champs, f=f, err=err, objet=None, pieces_form=True,
                               titre="Signaler un problème", bouton="Envoyer la demande", photos=True,
                               aide=(f"Logement : {current_user.logement.libelle}" if occ else None),
                               ariane=[("Réparations", url_for("reparations"))], retour=url_for("reparations"))

    @app.route("/reparation/<int:rid>")
    @login_required
    def reparation_fiche(rid):
        r = ou_404(Reparation, rid)
        if not peut_voir_reparation(r):
            abort(403)
        champs = F.champs_suivi()
        f = F.depuis_objet(champs, r, texte="")
        return render_template("reparation_fiche.html", r=r, pieces=pieces_de("reparation", r.id), champs=champs,
                               f=f, err={}, module=SOUS_MODULES["reparations"])

    @app.route("/reparation/<int:rid>/suivi", methods=["POST"])
    @login_required
    def reparation_suivi(rid):
        r = ou_404(Reparation, rid)
        if not peut_voir_reparation(r) or current_user.role == "direction":
            abort(403)
        pieces, e = lire_pieces()
        if current_user.gere:
            champs = F.champs_suivi()
            val, err, f = F.lire(champs)
            if e:
                err["pieces"] = e
            if val.get("statut") == "terminee" and not val.get("texte") and r.statut != "terminee":
                err["texte"] = "Indiquez ce qui a été fait pour clôturer la réparation."
            if err:
                return render_template("reparation_fiche.html", r=r, pieces=pieces_de("reparation", r.id),
                                       champs=champs, f=f, err=err, module=SOUS_MODULES["reparations"]), 422
            ancien = r.statut
            for k in ("intervenant", "date_intervention", "cout"):
                setattr(r, k, val.get(k))
            if val["statut"] != ancien:
                r.statut, r.statut_depuis = val["statut"], now()
                r.cloturee_le = now() if val["statut"] in ("terminee", "annulee") else None
            if val["statut"] != ancien or val.get("texte") or pieces:
                db.session.add(SuiviReparation(reparation_id=r.id, user_id=current_user.id,
                                               statut=val["statut"] if val["statut"] != ancien else None,
                                               texte=val.get("texte") or (f"{len(pieces)} photo(s) / document(s) ajouté(s)." if pieces else None)))
            journaliser("Réparation mise à jour", r.reference,
                        f"{STATUTS_REPARATION[ancien]} → {r.statut_libelle}" if r.statut != ancien else "détails / commentaire")
        else:
            # Occupant : commentaire et photos uniquement
            texte = (request.form.get("texte") or "").strip()[:4000]
            if e or (not texte and not pieces):
                flash(e or "Écrivez un commentaire ou ajoutez une photo.", "erreur")
                return redirect(url_for("reparation_fiche", rid=r.id) + "#suivi")
            db.session.add(SuiviReparation(reparation_id=r.id, user_id=current_user.id,
                                           texte=texte or f"{len(pieces)} photo(s) ajoutée(s)."))
        rattacher(pieces, "reparation", r.id)
        db.session.commit()
        flash("Suivi enregistré.", "succes")
        return redirect(url_for("reparation_fiche", rid=r.id))

    @app.route("/mon-logement")
    @login_required
    def mon_logement():
        if not current_user.occupant:
            return redirect(url_for("accueil"))
        l = current_user.logement
        liste = visibles_reparations().order_by(Reparation.signale_le.desc()).all() if l else []
        return render_template("mon_logement.html", l=l, liste=liste)

    # ---------------- Pièces jointes ---------------- #

    def objet_piece(objet, oid):
        modele = {"entreprise": Entreprise, "personne": Personne, "document": Document, "billet": Billet, "logement": Logement,
                  "loyer": Loyer, "facture": FactureEnergie, "reparation": Reparation}.get(objet)
        return ou_404(modele, oid) if modele else abort(404)

    def peut_voir_piece(p):
        if not current_user.occupant:
            return True
        return p.objet == "reparation" and (r := db.session.get(Reparation, p.objet_id)) and peut_voir_reparation(r)

    @app.route("/pieces/<objet>/<int:oid>", methods=["POST"])
    @gestion
    def piece_ajouter(objet, oid):
        if objet not in OBJETS_PIECE:
            abort(404)
        objet_piece(objet, oid)
        pieces, e = lire_pieces()
        if e or not pieces:
            flash(e or "Choisissez au moins un fichier.", "erreur")
        else:
            rattacher(pieces, objet, oid)
            journaliser("Pièce ajoutée", f"{objet} {oid}", ", ".join(p.nom_fichier for p in pieces))
            db.session.commit()
            flash(f"{len(pieces)} pièce(s) ajoutée(s).", "succes")
        retour = request.form.get("retour", "")
        return redirect(retour if retour.startswith("/") and not retour.startswith("//") else url_for("accueil"))

    @app.route("/piece/<int:pid>")
    @login_required
    def piece_voir(pid):
        p = ou_404(Piece, pid)
        if not peut_voir_piece(p):
            abort(403)
        resp = send_file(io.BytesIO(p.contenu), mimetype=p.mime, download_name=p.nom_fichier,
                         as_attachment=request.args.get("telecharger") == "1", max_age=0)
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        if not p.est_pdf:
            resp.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"
        resp.piece_jointe = True
        return resp

    @app.route("/piece/<int:pid>/supprimer", methods=["POST"])
    @gestion
    def piece_supprimer(pid):
        p = ou_404(Piece, pid)
        journaliser("Pièce supprimée", f"{p.objet} {p.objet_id}", p.nom_fichier)
        db.session.delete(p)
        db.session.commit()
        flash("Pièce supprimée.", "succes")
        retour = request.form.get("retour", "")
        return redirect(retour if retour.startswith("/") and not retour.startswith("//") else url_for("accueil"))

    # ---------------- Administration ---------------- #

    @app.route("/utilisateurs")
    @roles("admin")
    def utilisateurs():
        liste = User.query.options(selectinload(User.logement)).order_by(User.actif.desc(), User.nom).all()
        return render_template("utilisateurs.html", liste=liste)

    def formulaire_utilisateur(u=None):
        champs = F.champs_utilisateur(lambda: options_logements(tous=True), creation=u is None)
        if u is not None:
            champs.append(F.C("actif", "Compte actif", "case"))
        if request.method == "POST":
            val, err, f = F.lire(champs)
            if val.get("email"):
                autre = User.query.filter(func.lower(User.email) == val["email"])
                if u is not None:
                    autre = autre.filter(User.id != u.id)
                if autre.first():
                    err["email"] = "Un compte existe déjà avec cette adresse."
            if val.get("mot_de_passe") and len(val["mot_de_passe"]) < 10:
                err["mot_de_passe"] = "10 caractères minimum."
            if val.get("role") == "occupant" and not val.get("logement_id"):
                err["logement_id"] = "Choisissez le logement de l'occupant."
            if u is not None and u.id == current_user.id and (val.get("role") != "admin" or not val.get("actif")):
                err["role"] = "Vous ne pouvez pas retirer vos propres droits d'administrateur."
            if not err:
                nouveau = u is None
                if nouveau:
                    u = User()
                    db.session.add(u)
                F.appliquer(champs, u, val, exclure=("mot_de_passe",))
                if val["role"] != "occupant":
                    u.logement_id = None
                if val.get("mot_de_passe"):
                    u.set_password(val["mot_de_passe"])
                db.session.flush()
                journaliser(f"Compte {'créé' if nouveau else 'modifié'}", u.email, ROLES[u.role])
                db.session.commit()
                flash(f"Compte de {u.nom} enregistré.", "succes")
                return redirect(url_for("utilisateurs"))
        else:
            f, err = F.depuis_objet(champs, u), {}
            f["mot_de_passe"] = ""
        return render_template("formulaire.html", champs=champs, f=f, err=err, objet=u,
                               titre="Modifier le compte" if u else "Nouveau compte",
                               ariane=[("Utilisateurs", url_for("utilisateurs"))], retour=url_for("utilisateurs"),
                               aide="Avec le portail Futura, les accès se donnent plutôt depuis le portail "
                                    "(même connexion pour tous les modules).")

    @app.route("/utilisateurs/nouveau", methods=["GET", "POST"])
    @roles("admin")
    def utilisateur_nouveau():
        return formulaire_utilisateur()

    @app.route("/utilisateur/<int:uid>/modifier", methods=["GET", "POST"])
    @roles("admin")
    def utilisateur_modifier(uid):
        return formulaire_utilisateur(ou_404(User, uid))

    @app.route("/parametres/sauvegarde-logements")
    @roles("admin")
    def sauvegarde_logements():
        """Télécharge la sauvegarde des logements importés supprimés (avec leurs paiements)."""
        import json
        p = db.session.get(Parametre, "sauvegarde_logements_importes")
        if not p:
            abort(404)
        lignes = []
        for d in json.loads(p.valeur):
            base = [d.get("batiment"), d.get("numero"), d.get("residents"), d.get("loyer"), d.get("charges"),
                    d.get("periodicite"), d.get("montant_periode"), d.get("bail_debut"), d.get("bail_fin"),
                    d.get("mode_paiement"), d.get("notes")]
            for x in d["paiements"] or [{}]:
                lignes.append(base + [x.get("du"), x.get("au"), x.get("montant"), x.get("date_paiement")])
        return exporter_excel("sauvegarde_logements_importes", "Sauvegarde des logements importés", [
            "Bâtiment", "N°", "Résidents", "Loyer mensuel", "Charges", "Périodicité (mois)", "Montant période",
            "Période en cours : début", "Période en cours : fin", "Mode", "Notes",
            "Paiement : du", "Paiement : au", "Montant payé", "Payé le"], lignes,
            largeurs=[22, 14, 24, 14, 12, 10, 14, 12, 12, 16, 50, 12, 12, 14, 12])

    @app.route("/parametres", methods=["GET", "POST"])
    @roles("admin")
    def parametres():
        champs = [F.C("alerte_documents_jours", "Alerte avant l'expiration d'un visa, d'une carte de séjour ou d'un passeport",
                      "entier", requis=True, min=7, max=365, aide="En jours. Par défaut : 30 jours."),
                  F.C("alerte_bail_jours", "Notification avant la fin de la période de loyer", "entier", requis=True,
                      min=7, max=365, aide="En jours. Par défaut : 30 jours (1 mois).")]
        if request.method == "POST":
            val, err, f = F.lire(champs)
            if not err:
                for k, v in val.items():
                    p = db.session.get(Parametre, k) or Parametre(cle=k, valeur="")
                    p.valeur, p.updated_by_id = str(v), current_user.id
                    db.session.add(p)
                journaliser("Réglages des alertes modifiés", "", ", ".join(f"{k} = {v}" for k, v in val.items()))
                db.session.commit()
                flash("Réglages enregistrés.", "succes")
                return redirect(url_for("parametres"))
        else:
            f, err = {"alerte_documents_jours": seuil_docs(), "alerte_bail_jours": seuil_bail()}, {}
        return render_template("formulaire.html", champs=champs, f=f, err=err, objet=None, titre="Réglages des alertes",
                               ariane=[("Administration", None)], retour=url_for("tableau_de_bord"))

    @app.route("/journal")
    @roles("admin")
    def journal():
        page = Journal.query.options(selectinload(Journal.user)).order_by(Journal.date.desc()) \
            .paginate(page=args_page(), per_page=50, error_out=False)
        return render_template("journal.html", page=page)


# --------------------------------------------------------------------------- #
#  Commandes
# --------------------------------------------------------------------------- #

def register_cli(app):

    @app.cli.command("creer-admin")
    @click.argument("email")
    @click.argument("nom")
    @click.password_option()
    def creer_admin(email, nom, password):
        """Crée (ou réactive) un compte administrateur."""
        u = User.query.filter_by(email=email.lower()).first() or User(email=email.lower())
        u.nom, u.role, u.actif = nom, "admin", True
        u.set_password(password)
        db.session.add(u)
        db.session.commit()
        click.echo(f"Administrateur {u.email} prêt.")

    @app.cli.command("seed-demo")
    def seed_demo():
        """Données de démonstration (mot de passe de tous les comptes : Futura2026)."""
        from demo import charger
        charger()
        click.echo("Données de démonstration chargées. Mot de passe : Futura2026")

"""
Édition imprimable (PDF) du questionnaire et des réponses — réservée au staff.

Deux vues :
  - impression          : le CONFIGURATEUR (formulaire à gauche, aperçu à droite) ;
  - impression_document : le DOCUMENT lui-même, page HTML autonome mise en forme
                          pour l'impression (@page, sauts de page). Le PDF est
                          produit par « Imprimer → Enregistrer au format PDF » du
                          navigateur : aucune dépendance serveur.

Tous les réglages passent dans l'URL (GET) : une configuration se partage ou se
met en favori, sans migration. `Options.depuis(request.GET)` les lit ; en
l'absence du marqueur `c=1` (première visite), on applique les valeurs par
défaut.

Le document comporte jusqu'à cinq parties : page de titre, sommaire, textes de
l'étude, partie principale (questionnaire vierge OU questionnaire + résultats
agrégés) et copies individuelles (une par participant). Chaque question est
rendue par un seul gabarit (`_imp_question.html`) à partir d'une « vue » (dict)
préparée ici selon le mode : `vierge`, `agrege` ou `individuel`.

Comme l'export CSV, seules les réponses des passages TERMINÉS sont prises en
compte, et le code d'accès n'apparaît jamais dans le document (le participant
est désigné par le préfixe de son jeton anonyme, comme dans la page Résultats).
"""
from __future__ import annotations

import json
import os
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from django.contrib.admin.views.decorators import staff_member_required
from django.db.models import Count, Q
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin

from .models import (
    Configuration, Groupe, Participant, Passage, Question, Reponse, ReponseProfil,
)


# ---------------------------------------------------------------------------
# Options (lues depuis l'URL)
# ---------------------------------------------------------------------------
REGROUPEMENTS = [
    ("groupes", "Par groupe (ordre de l'éditeur)"),
    ("ecrans", "Par groupe, écrans séparés (sauts de page)"),
    ("portee", "Par portée (profil / tirés / hors tirage)"),
    ("type", "Par type de question"),
    ("continu", "Liste continue, sans intertitres"),
]
NUMEROTATIONS = [
    ("continue", "Continue (Q1, Q2…)"),
    ("section", "Par section (1.1, 1.2…)"),
    ("code", "Code de la question"),
    ("aucune", "Aucune"),
]
PRINCIPALES = [
    ("vierge", "Questionnaire vierge"),
    ("agrege", "Questionnaire + résultats agrégés"),
    ("aucun", "Aucune (copies individuelles seules)"),
]
MEDIAS = [("encart", "Encart descriptif"), ("aucun", "Masqués")]
STYLES_INDIV = [("compact", "Compact (question → réponse)"), ("formulaire", "Formulaire rempli")]
ORDRES_INDIV = [("editeur", "Ordre du questionnaire"), ("chrono", "Ordre chronologique du parcours")]
ORIENTATIONS = [("portrait", "Portrait"), ("landscape", "Paysage")]
TAILLES = [("normale", "Normale"), ("compacte", "Compacte")]

_CHOIX_VALIDES = {
    "regroupement": REGROUPEMENTS, "numerotation": NUMEROTATIONS, "principal": PRINCIPALES,
    "medias": MEDIAS, "style_indiv": STYLES_INDIV, "ordre_indiv": ORDRES_INDIV, "orientation": ORIENTATIONS, "taille": TAILLES,
}
_BOOLEENS = (
    "titre", "sommaire", "textes", "consignes", "aide", "codes", "types", "obligatoire",
    "individuelles", "non_abordes", "saut_section", "saut_participant",
)


@dataclass
class Options:
    # Document
    titre: bool = True
    sommaire: bool = False
    textes: bool = False
    orientation: str = "portrait"
    taille: str = "normale"
    # Organisation
    regroupement: str = "groupes"
    numerotation: str = "continue"
    saut_section: bool = False
    # Contenu des questions
    consignes: bool = True
    aide: bool = True
    codes: bool = True
    types: bool = False
    obligatoire: bool = False
    medias: str = "encart"
    # Réponses
    principal: str = "vierge"
    verbatims: int = 20          # 0 = tous
    individuelles: bool = False
    style_indiv: str = "compact"
    ordre_indiv: str = "editeur"
    non_abordes: bool = False
    saut_participant: bool = True
    # Sélections (None = valeur par défaut). Chacune existe sous deux formes,
    # pour garder l'URL courte : la liste des inclus OU celle des exclus (le
    # configurateur envoie la plus courte des deux).
    questions: set | None = None      # questions affichées (défaut : actives)
    questions_exclues: set | None = None
    reponses: set | None = None       # questions dont on montre les réponses (défaut : toutes)
    reponses_exclues: set | None = None
    participants: set | None = None   # copies individuelles (défaut : tous les répondants)
    participants_exclus: set | None = None
    # Filtre : critères cumulés (ET) sur les réponses, voir `filtrer_participants`.
    filtres: list = field(default_factory=list)

    @classmethod
    def depuis(cls, get):
        """Options depuis un QueryDict. Sans `c=1` : valeurs par défaut."""
        if get.get("c") != "1":
            return cls()
        o = cls()
        for nom in _BOOLEENS:
            setattr(o, nom, get.get(nom) == "1")
        for nom, choix in _CHOIX_VALIDES.items():
            v = get.get(nom)
            if v in {c for c, _ in choix}:
                setattr(o, nom, v)
        try:
            o.verbatims = max(0, min(int(get.get("verbatims", o.verbatims)), 10000))
        except (TypeError, ValueError):
            pass
        # Listes d'ids : `q=1.2.3` (inclus) ou `qx=4.5` (exclus, parmi toutes les
        # questions) ; de même r/rx et p/px (exclus parmi les répondants). Une
        # liste absente = valeur par défaut ; `q=` (vide) = sélection vide.
        o.questions, o.questions_exclues = _selection(get, "q", "qx")
        o.reponses, o.reponses_exclues = _selection(get, "r", "rx")
        if get.get("p_tous") != "1":
            o.participants, o.participants_exclus = _selection(get, "p", "px")
        o.filtres = _lire_filtres(get.getlist("f"))
        return o

    def questions_affichees(self, questions):
        if self.questions_exclues is not None:
            return [q for q in questions if q.id not in self.questions_exclues]
        if self.questions is None:
            return [q for q in questions if _active(q)]
        return [q for q in questions if q.id in self.questions]

    def avec_reponses(self, q):
        if self.reponses_exclues is not None:
            return q.id not in self.reponses_exclues
        return self.reponses is None or q.id in self.reponses


def _ids(valeurs):
    """Ids entiers depuis des valeurs répétées et/ou jointes par « . » ou « , »."""
    ids = set()
    for v in valeurs:
        for morceau in v.replace(",", ".").split("."):
            try:
                ids.add(int(morceau))
            except ValueError:
                pass
    return ids


def _selection(get, inclus, exclus):
    """(ids inclus, ids exclus) ; au plus un des deux est renseigné, None sinon."""
    if inclus in get:
        return _ids(get.getlist(inclus)), None
    if exclus in get:
        return None, _ids(get.getlist(exclus))
    return None, None


MAX_FILTRES = 10


def _lire_filtres(valeurs):
    """
    Critères de filtre : un paramètre `f` par critère, objet JSON dont `q` est
    l'id de la question (le reste dépend du type, voir `_critere`). Les entrées
    illisibles sont ignorées ; la validation fine se fait à l'application.
    """
    filtres = []
    for brut in valeurs[:MAX_FILTRES]:
        try:
            f = json.loads(brut)
            f["q"] = int(f["q"])
        except (ValueError, TypeError, KeyError):
            continue
        if isinstance(f, dict):
            filtres.append(f)
    return filtres


def _active(q):
    return q.active and (q.groupe is None or q.groupe.active)


# ---------------------------------------------------------------------------
# Chargement et structure
# ---------------------------------------------------------------------------
def _toutes_questions():
    """Toutes les questions, groupes dans l'ordre de l'éditeur, « sans groupe » à la fin."""
    qs = list(
        Question.objects.select_related("groupe", "groupe__media", "media")
        .prefetch_related("choix", "sous_questions")
    )
    qs.sort(key=lambda q: (
        q.groupe is None,
        q.groupe.ordre if q.groupe else 0, q.groupe_id or 0, q.ordre, q.id,
    ))
    for q in qs:
        q.choix_liste = list(q.choix.all())
        q.sq_liste = list(q.sous_questions.all())
        for m in (q.media, q.groupe.media if q.groupe else None):
            if m is not None:
                m.nom_fichier = os.path.basename(m.fichier)
    return qs


def _ecrans(questions):
    """
    Numéro d'écran de chaque question dans son groupe, d'après les questions
    ACTIVES (c'est-à-dire l'écran réel vu par le participant). {qid: n}.
    Les groupes à un seul écran ne sont pas marqués.
    """
    par_groupe = defaultdict(list)
    for q in questions:
        if q.groupe_id and q.active:
            par_groupe[q.groupe_id].append(q)
    res = {}
    for liste in par_groupe.values():
        n, num = 1, {}
        for i, q in enumerate(liste):
            if i and q.saut_de_page:
                n += 1
            num[q.id] = n
        if n > 1:
            res.update(num)
    return res


def _portee_libelle(g):
    if g is None:
        return "Sans groupe"
    if g.portee == Groupe.PROFIL:
        return "Profil (posé une fois)"
    return "Tiré au sort" if g.inclure_tirage else "Hors tirage"


def _bloc(groupe, questions, titre=True):
    return {
        "groupe": groupe,
        "titre": (str(groupe) if groupe else "Questions sans groupe") if titre else "",
        "portee": _portee_libelle(groupe) if titre else "",
        "questions": questions,
    }


def _par_groupe(questions):
    """[(groupe, [questions])] en conservant l'ordre."""
    res = []
    for q in questions:
        if res and res[-1][0] == q.groupe:
            res[-1][1].append(q)
        else:
            res.append((q.groupe, [q]))
    return res


def structurer(questions, opts):
    """
    Découpe une liste ordonnée de questions en sections → blocs → questions
    selon `opts.regroupement`. Une section a un titre (sauf liste continue) ;
    un bloc correspond à un groupe (titre, consigne, média) quand c'est utile.
    """
    mode = opts.regroupement
    sections = []
    if mode in ("groupes", "ecrans"):
        for g, qs in _par_groupe(questions):
            b = _bloc(g, qs)
            sections.append({"titre": b["titre"], "portee": b["portee"],
                             "blocs": [dict(b, titre="", portee="")]})
    elif mode == "portee":
        rubriques = [
            ("Profil", lambda g: g is not None and g.portee == Groupe.PROFIL),
            ("Groupes tirés au sort", lambda g: g is not None and g.portee != Groupe.PROFIL and g.inclure_tirage),
            ("Groupes hors tirage", lambda g: g is not None and g.portee != Groupe.PROFIL and not g.inclure_tirage),
            ("Sans groupe", lambda g: g is None),
        ]
        for titre, filtre in rubriques:
            blocs = [_bloc(g, qs) for g, qs in _par_groupe(questions) if filtre(g)]
            if blocs:
                sections.append({"titre": titre, "portee": "", "blocs": blocs})
    elif mode == "type":
        for code, libelle in Question.TYPE_CHOICES:
            qs = [q for q in questions if q.type == code]
            if qs:
                sections.append({"titre": libelle, "portee": "", "blocs": [_bloc(None, qs, titre=False)]})
    else:  # continu
        if questions:
            sections.append({"titre": "", "portee": "", "blocs": [_bloc(None, questions, titre=False)]})
    for i, s in enumerate(sections, 1):
        s["ancre"] = f"s-{i}"
    return sections


def numeroter(sections, opts):
    """Attache `q.num` (libellé de numéro) selon `opts.numerotation`."""
    n = 0
    for si, s in enumerate(sections, 1):
        k = 0
        for b in s["blocs"]:
            for q in b["questions"]:
                n += 1
                k += 1
                q.num = {
                    "continue": f"Q{n}",
                    "section": f"{si}.{k}",
                    "code": q.code,
                }.get(opts.numerotation, "")


# ---------------------------------------------------------------------------
# Réponses
# ---------------------------------------------------------------------------
def _eclater(q, sqid, valeur):
    """
    Normalise une réponse en [(sqid, valeur)]. Une matrice de PROFIL est stockée
    jointe par « | » dans l'ordre des sous-questions : on la redéplie.
    """
    if q.type == Question.MATRICE and sqid is None:
        morceaux = valeur.split("|") if valeur else []
        return list(zip((sq.id for sq in q.sq_liste), morceaux))
    return [(sqid, valeur)]


def _reponses(questions, participants=None):
    """
    Réponses (passages terminés + profil) des questions données :
    {qid: [(participant_id, sqid, valeur)]}, éventuellement restreintes à
    certains participants.
    """
    par_id = {q.id: q for q in questions}
    res = defaultdict(list)
    rep = Reponse.objects.filter(question_id__in=par_id, passage__fin__isnull=False)
    prof = ReponseProfil.objects.filter(question_id__in=par_id)
    if participants is not None:
        rep = rep.filter(passage__participant_id__in=participants)
        prof = prof.filter(participant_id__in=participants)
    for qid, sqid, val, pid in rep.values_list("question_id", "sous_question_id", "valeur", "passage__participant_id"):
        res[qid].extend((pid, s, v) for s, v in _eclater(par_id[qid], sqid, val))
    for qid, val, pid in prof.values_list("question_id", "valeur", "participant_id"):
        res[qid].extend((pid, s, v) for s, v in _eclater(par_id[qid], None, val))
    return res


def _pct(n, base):
    return round(100 * n / base) if base else 0


def _nombre(x, dec=1):
    """Nombre formaté à la française (virgule), en chaîne : jamais localisé par le gabarit."""
    return f"{x:.{dec}f}".replace(".", ",")


def _fond(pct):
    """Opacité du fond d'une cellule de matrice (carte de chaleur), en chaîne CSS."""
    return f"{0.08 + 0.5 * pct / 100:.2f}" if pct else "0"


def _valeurs(q, v):
    """Liste des valeurs d'une réponse simple (choix multiples / classement : jointes par « | »)."""
    if not v:
        return []
    if q.type == Question.DRAGDROP or (q.type in (Question.CHOIX, Question.CARTES) and q.choix_multiple):
        return [s for s in v.split("|") if s]
    return [v]


def _libelle(q, valeur):
    for c in q.choix_liste:
        if c.valeur == valeur:
            return c.libelle
    return valeur


# ---------------------------------------------------------------------------
# Vues de question (une par mode)
# ---------------------------------------------------------------------------
def _vue_base(q, mode, opts):
    return {
        "q": q, "mode": mode, "num": getattr(q, "num", ""),
        "groupe_meta": opts.regroupement in ("type", "continu"),
        "lignes_texte": 5 if q.type == Question.LONGTEXT else 2,
    }


def vue_vierge(q, opts):
    v = _vue_base(q, "vierge", opts)
    if q.type == Question.ECHELLE:
        v["grads"] = [{"libelle": str(x)} for x in q.plage]
    elif q.type in (Question.CHOIX, Question.CARTES, Question.DRAGDROP):
        v["options"] = [{"libelle": c.libelle, "description": c.description} for c in q.choix_liste]
    elif q.type == Question.MATRICE:
        v["colonnes"] = [c.libelle for c in q.choix_liste]
        v["lignes"] = [{"libelle": sq.libelle, "cellules": [{}] * len(q.choix_liste)} for sq in q.sq_liste]
    return v


def vue_agregee(q, opts, entrees):
    """Statistiques descriptives d'une question à partir de [(pid, sqid, valeur)]."""
    v = _vue_base(q, "agrege", opts)
    remplies = [(pid, sqid, val) for pid, sqid, val in entrees if val]
    n = len({pid for pid, _, _ in remplies})
    v["n"] = n

    if q.type == Question.ECHELLE:
        nombres = []
        for _, _, val in remplies:
            try:
                nombres.append(int(val))
            except ValueError:
                pass
        compte = Counter(nombres)
        base = len(nombres)
        v["grads"] = [{"libelle": str(x), "n": compte[x], "pct": _pct(compte[x], base)} for x in q.plage]
        if nombres:
            v["moyenne"] = _nombre(statistics.mean(nombres), 2)
            v["mediane"] = _nombre(statistics.median(nombres), 1).removesuffix(",0")
            v["ecart_type"] = _nombre(statistics.pstdev(nombres), 2)

    elif q.type in (Question.CHOIX, Question.CARTES):
        compte = Counter(s for _, _, val in remplies for s in _valeurs(q, val))
        connues = {c.valeur for c in q.choix_liste}
        v["options"] = [
            {"libelle": c.libelle, "description": c.description,
             "n": compte[c.valeur], "pct": _pct(compte[c.valeur], n)}
            for c in q.choix_liste
        ]
        v["autres"] = [
            {"libelle": val, "n": k, "pct": _pct(k, n)}
            for val, k in compte.most_common() if val not in connues
        ]

    elif q.type == Question.MATRICE:
        par_sq = defaultdict(Counter)
        for _, sqid, val in remplies:
            par_sq[sqid][val] += 1
        v["colonnes"] = [c.libelle for c in q.choix_liste]
        v["lignes"] = []
        for sq in q.sq_liste:
            c = par_sq[sq.id]
            base = sum(c.values())
            cellules = []
            for ch in q.choix_liste:
                p = _pct(c[ch.valeur], base)
                cellules.append({"n": c[ch.valeur], "pct": p, "fond": _fond(p)})
            v["lignes"].append({"libelle": sq.libelle, "n": base, "cellules": cellules})

    elif q.type == Question.DRAGDROP:
        k = len(q.choix_liste)
        rangs = {c.valeur: [] for c in q.choix_liste}
        for _, _, val in remplies:
            for i, s in enumerate(_valeurs(q, val), 1):
                if s in rangs:
                    rangs[s].append(i)
        items = []
        for c in q.choix_liste:
            r = rangs[c.valeur]
            compte = Counter(r)
            items.append({
                "libelle": c.libelle,
                "moyen_val": statistics.mean(r) if r else float("inf"),
                "moyen": _nombre(statistics.mean(r), 2) if r else "—",
                "distribution": [
                    {"n": compte[i], "fond": _fond(_pct(compte[i], len(r)))} for i in range(1, k + 1)
                ],
            })
        items.sort(key=lambda it: it["moyen_val"])
        v["rangs"] = items
        v["positions"] = list(range(1, k + 1))

    else:  # texte / longtext
        textes = [val for _, _, val in remplies]
        limite = opts.verbatims or len(textes)
        v["verbatims"] = textes[:limite]
        v["restants"] = max(0, len(textes) - limite)
    return v


def vue_individuelle(q, opts, entrees):
    """Réponse d'UN participant à une question (entrees : [(pid, sqid, valeur)])."""
    v = _vue_base(q, "individuel", opts)
    v["compact"] = opts.style_indiv == "compact"
    remplies = [(sqid, val) for _, sqid, val in entrees if val]
    v["vide"] = not remplies

    if q.type == Question.MATRICE:
        choisi = {sqid: val for sqid, val in remplies}
        v["colonnes"] = [c.libelle for c in q.choix_liste]
        v["lignes"] = [{
            "libelle": sq.libelle,
            "choisi": _libelle(q, choisi[sq.id]) if sq.id in choisi else "",
            "cellules": [{"coche": choisi.get(sq.id) == c.valeur} for c in q.choix_liste],
        } for sq in q.sq_liste]
        return v

    valeur = remplies[0][1] if remplies else ""
    valeurs = _valeurs(q, valeur)
    if q.type == Question.ECHELLE:
        v["grads"] = [{"libelle": str(x), "coche": str(x) == valeur} for x in q.plage]
        v["resume"] = valeur
    elif q.type in (Question.CHOIX, Question.CARTES):
        connues = {c.valeur for c in q.choix_liste}
        v["options"] = [{"libelle": c.libelle, "description": c.description, "coche": c.valeur in valeurs}
                        for c in q.choix_liste]
        v["autres"] = [s for s in valeurs if s not in connues]
        v["resume"] = ", ".join(_libelle(q, s) for s in valeurs)
    elif q.type == Question.DRAGDROP:
        v["classement"] = [_libelle(q, s) for s in valeurs]
    else:
        v["texte"] = valeur
    return v


# ---------------------------------------------------------------------------
# Assemblage du document
# ---------------------------------------------------------------------------
def _remplir(sections, fabrique, opts, ecrans):
    """
    Attache à chaque bloc la liste `vues` (fabrique(q) → vue ou None). Les
    sections sans aucune vue sont retirées, sauf celles marquées `garder`
    (étape de parcours non terminée, liste des groupes non abordés).
    """
    for s in sections:
        for b in s["blocs"]:
            vues, precedent = [], None
            for q in b["questions"]:
                v = fabrique(q)
                if v is None:
                    continue
                e = ecrans.get(q.id) if opts.regroupement == "ecrans" else None
                v["ecran"] = e if e and e != precedent else None
                precedent = e
                vues.append(v)
            b["vues"] = vues
        s["vide"] = not any(b["vues"] for b in s["blocs"])
    return [s for s in sections if not s["vide"] or s.get("garder")]


# ---------------------------------------------------------------------------
# Filtre : participants ayant donné telle réponse à telle question
# ---------------------------------------------------------------------------
def _critere(q, f):
    """
    Traduit un critère brut en (prédicat, description), ou None s'il est
    incomplet / invalide. Le prédicat reçoit les réponses d'UN participant à la
    question : [(sqid, valeur)]. Selon le type :
      - choix / cartes : {"v": [valeurs]}         → a choisi l'une d'elles
      - echelle        : {"min": a, "max": b}     → valeur dans [a, b]
      - matrice        : {"sq": id, "v": [...]}   → la ligne a reçu l'une d'elles
      - dragdrop       : {"item": v, "rang": n}   → élément classé dans les n premiers
      - texte          : {"texte": "mot"}         → contient le mot (vide : a répondu)
    """
    def valeurs_connues():
        connues = {c.valeur for c in q.choix_liste}
        vals = [str(v) for v in f.get("v", []) if str(v) in connues] if isinstance(f.get("v"), list) else []
        return vals

    if q.type in (Question.CHOIX, Question.CARTES):
        vals = valeurs_connues()
        if not vals:
            return None
        cibles = set(vals)
        return (lambda rep: any(s in cibles for _, v in rep for s in _valeurs(q, v)),
                " ou ".join(f"« {_libelle(q, v)} »" for v in vals))

    if q.type == Question.ECHELLE:
        if q.min_val is None or q.max_val is None:
            return None
        try:
            mn = int(f.get("min", q.min_val))
            mx = int(f.get("max", q.max_val))
        except (TypeError, ValueError):
            return None
        mn, mx = min(mn, mx), max(mn, mx)

        def pred(rep):
            for _, v in rep:
                try:
                    if mn <= int(v) <= mx:
                        return True
                except ValueError:
                    pass
            return False
        return pred, (f"= {mn}" if mn == mx else f"entre {mn} et {mx}")

    if q.type == Question.MATRICE:
        sq = next((s for s in q.sq_liste if str(s.id) == str(f.get("sq"))), None)
        vals = valeurs_connues()
        if sq is None or not vals:
            return None
        cibles = set(vals)
        return (lambda rep: any(sqid == sq.id and v in cibles for sqid, v in rep),
                f"ligne « {sq.libelle} » : " + " ou ".join(f"« {_libelle(q, v)} »" for v in vals))

    if q.type == Question.DRAGDROP:
        item = str(f.get("item", ""))
        if item not in {c.valeur for c in q.choix_liste}:
            return None
        try:
            rang = max(1, int(f.get("rang", 1)))
        except (TypeError, ValueError):
            return None
        desc = "en 1re position" if rang == 1 else f"dans les {rang} premiers"
        return (lambda rep: any(item in _valeurs(q, v)[:rang] for _, v in rep),
                f"« {_libelle(q, item)} » classé {desc}")

    # texte / longtext
    mot = str(f.get("texte", "")).strip()
    if mot:
        cle = mot.casefold()
        return (lambda rep: any(cle in v.casefold() for _, v in rep), f"contient « {mot} »")
    return (lambda rep: any(v.strip() for _, v in rep), "a répondu")


def filtrer_participants(opts, toutes):
    """
    Applique les critères (cumulés : ET). Retourne None sans filtre valide,
    sinon {"ids": set, "criteres": [description], "nb", "total"}.
    """
    par_id = {q.id: q for q in toutes}
    criteres = []
    for f in opts.filtres:
        q = par_id.get(f["q"])
        c = _critere(q, f) if q else None
        if c:
            criteres.append((q, *c))
    if not criteres:
        return None

    reponses = _reponses(list({q.id: q for q, _, _ in criteres}.values()))
    ids = None
    descriptions = []
    for q, pred, desc in criteres:
        par_p = defaultdict(list)
        for pid, sqid, v in reponses.get(q.id, []):
            if v:
                par_p[pid].append((sqid, v))
        retenus = {pid for pid, rep in par_p.items() if pred(rep)}
        ids = retenus if ids is None else ids & retenus
        descriptions.append(f"{q.code} — {q.libelle} : {desc}")
    return {
        "ids": ids,
        "criteres": descriptions,
        "nb": len(ids),
        "total": _participants_repondants().count(),
    }


# ---------------------------------------------------------------------------
# Copies individuelles et parcours
# ---------------------------------------------------------------------------
def _participants_repondants():
    """Participants ayant terminé au moins un groupe ou renseigné leur profil."""
    return Participant.objects.annotate(
        nb_termines=Count("passages", filter=Q(passages__fin__isnull=False), distinct=True),
        nb_profil=Count("reponses_profil", distinct=True),
    ).filter(Q(nb_termines__gt=0) | Q(nb_profil__gt=0)).order_by("cree_le", "id")


def _participants(opts, filtre=None):
    qs = _participants_repondants()
    if opts.participants is not None:
        qs = qs.filter(pk__in=opts.participants)
    elif opts.participants_exclus is not None:
        qs = qs.exclude(pk__in=opts.participants_exclus)
    if filtre is not None:
        qs = qs.filter(pk__in=filtre["ids"])
    return list(qs)


def _groupes_faits(participant_ids):
    """{pid: {groupe_id}} : groupes terminés + groupes de profil renseignés."""
    faits = defaultdict(set)
    for pid, gid in Passage.objects.filter(
        participant_id__in=participant_ids, fin__isnull=False,
    ).values_list("participant_id", "groupe_id"):
        faits[pid].add(gid)
    for pid, gid in ReponseProfil.objects.filter(
        participant_id__in=participant_ids, question__groupe__isnull=False,
    ).values_list("participant_id", "question__groupe_id"):
        faits[pid].add(gid)
    return faits


def _duree(debut, fin):
    """Durée lisible (« 3 min 05 s ») entre deux instants, ou "" si inconnue."""
    if not debut or not fin:
        return ""
    return _duree_lisible((fin - debut).total_seconds())


def _duree_lisible(secondes):
    s = max(0, int(secondes))
    if s < 60:
        return f"{s} s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m} min {s:02d} s"
    h, m = divmod(m, 60)
    return f"{h} h {m:02d} min"


def _parcours(passages, contexte):
    """
    Résumé du parcours d'un participant : étapes dans l'ordre où les groupes
    ont été tirés, durée de chacune, et comment le parcours s'est terminé.
    """
    etapes = [{
        "titre": str(pas.groupe),
        "duree": _duree(pas.debut, pas.fin),
        "termine": pas.fin is not None,
    } for pas in passages]
    termines = [pas for pas in passages if pas.fin]
    faits_tirables = sum(1 for pas in termines if pas.groupe_id in contexte["tirables"])
    if any(pas.fin is None for pas in passages):
        fin = "dernier groupe commencé mais non terminé"
    elif contexte["max_groupes"] and len(termines) >= contexte["max_groupes"]:
        fin = "nombre maximal de groupes atteint"
    elif contexte["tirables"] and faits_tirables >= len(contexte["tirables"]):
        fin = "tous les groupes faits"
    elif termines:
        fin = f"arrêt après {len(termines)} groupe{'s' if len(termines) > 1 else ''}"
    else:
        fin = "aucun groupe terminé"
    total = sum(((pas.fin - pas.debut).total_seconds() for pas in termines), 0.0)
    return {
        "etapes": etapes,
        "fin": fin,
        "duree_totale": _duree_lisible(total) if termines else "",
    }


def _sections_chrono(p, questions, passages, fait, opts):
    """
    Sections d'une copie en ordre CHRONOLOGIQUE : le profil (posé au début),
    puis une section par passage dans l'ordre où les groupes ont été tirés.
    """
    par_groupe = defaultdict(list)
    for q in questions:
        par_groupe[q.groupe_id].append(q)
    sections = []
    profil = [(g, qs) for g, qs in _par_groupe(questions)
              if g is not None and g.portee == Groupe.PROFIL and g.id in fait]
    if profil:
        sections.append({"titre": "Profil", "portee": "au début du parcours",
                         "blocs": [_bloc(g, qs) for g, qs in profil]})
    for i, pas in enumerate(passages, 1):
        b = _bloc(pas.groupe, par_groupe.get(pas.groupe_id, []) if pas.fin else [])
        sections.append({
            "titre": f"Étape {i} — {pas.groupe}",
            "portee": _portee_libelle(pas.groupe),
            "etape": {"debut": pas.debut, "duree": _duree(pas.debut, pas.fin), "termine": pas.fin is not None},
            "note": "" if pas.fin else "Groupe commencé mais non terminé : aucune réponse enregistrée.",
            "garder": pas.fin is None,
            "blocs": [dict(b, titre="", portee="")],
        })
    if opts.non_abordes:
        vus = {pas.groupe_id for pas in passages}
        restants = [str(g) for g in Groupe.objects.filter(portee=Groupe.STANDARD, active=True)
                    .order_by("ordre", "id") if g.id not in vus]
        if restants:
            sections.append({"titre": "Groupes non abordés", "portee": "", "garder": True,
                             "note": ", ".join(restants), "blocs": []})
    for i, s in enumerate(sections, 1):
        s["ancre"] = f"s-{i}"
    return sections


def _copies_individuelles(questions, opts, ecrans, filtre=None):
    """Une copie par participant : résumé du parcours + sections → blocs → vues."""
    questions = [q for q in questions if opts.avec_reponses(q)]
    participants = _participants(opts, filtre)
    ids = [p.id for p in participants]
    reponses = _reponses(questions, ids)
    par_participant = defaultdict(lambda: defaultdict(list))
    for qid, entrees in reponses.items():
        for e in entrees:
            par_participant[e[0]][qid].append(e)
    faits = _groupes_faits(ids)
    passages = defaultdict(list)
    for pas in Passage.objects.filter(participant_id__in=ids).select_related("groupe").order_by("debut", "id"):
        passages[pas.participant_id].append(pas)
    config = Configuration.charger()
    contexte = {
        "max_groupes": config.max_groupes,
        "tirables": set(Groupe.objects.filter(
            portee=Groupe.STANDARD, active=True, inclure_tirage=True).values_list("id", flat=True)),
    }

    copies = []
    for p in participants:
        fait = faits.get(p.id, set())

        def fabrique(q, p=p, fait=fait):
            if q.groupe_id not in fait:
                if not opts.non_abordes:
                    return None
                v = _vue_base(q, "individuel", opts)
                v["non_aborde"] = True
                return v
            return vue_individuelle(q, opts, par_participant[p.id].get(q.id, []))

        if opts.ordre_indiv == "chrono":
            brutes = _sections_chrono(p, questions, passages[p.id], fait, opts)
        else:
            brutes = structurer(questions, opts)
        copies.append({
            "participant": p,
            "parcours": _parcours(passages[p.id], contexte) if passages[p.id] else None,
            "sections": _remplir(brutes, fabrique, opts, ecrans),
        })
    return copies


def _titre_document(opts):
    parties = []
    if opts.principal == "vierge":
        parties.append("Questionnaire")
    elif opts.principal == "agrege":
        parties.append("Questionnaire et résultats")
    if opts.individuelles:
        parties.append("réponses individuelles" if parties else "Réponses individuelles")
    return " — ".join(parties) or "Document vide"


def construire(opts):
    """Contexte complet du document."""
    toutes = _toutes_questions()
    ecrans = _ecrans(toutes)
    questions = opts.questions_affichees(toutes)
    filtre = filtrer_participants(opts, toutes)

    sections = structurer(questions, opts)
    numeroter(sections, opts)

    principal = []
    if opts.principal == "vierge":
        principal = _remplir(sections, lambda q: vue_vierge(q, opts), opts, ecrans)
    elif opts.principal == "agrege":
        reponses = _reponses([q for q in questions if opts.avec_reponses(q)],
                             filtre["ids"] if filtre else None)

        def fabrique(q):
            if not opts.avec_reponses(q):
                return vue_vierge(q, opts)
            return vue_agregee(q, opts, reponses.get(q.id, []))
        principal = _remplir(sections, fabrique, opts, ecrans)

    copies = _copies_individuelles(questions, opts, ecrans, filtre) if opts.individuelles else []

    config = Configuration.charger()
    maintenant = timezone.localtime()
    return {
        "opts": opts,
        "config": config,
        "filtre": filtre,
        "titre_document": _titre_document(opts),
        "nom_fichier": f"{config.nom_etude} — {_titre_document(opts)} — {maintenant:%Y-%m-%d}",
        "date_edition": maintenant,
        "principal": principal,
        "copies": copies,
        "nb_questions": len(questions),
        "nb_participants": Participant.objects.filter(passages__fin__isnull=False).distinct().count(),
        "nb_passages": Passage.objects.filter(fin__isnull=False).count(),
    }


# ---------------------------------------------------------------------------
# Vues HTTP
# ---------------------------------------------------------------------------
@staff_member_required
@xframe_options_sameorigin  # affiché dans l'iframe d'aperçu du configurateur
def impression_document(request):
    return render(request, "etude/impression_document.html", construire(Options.depuis(request.GET)))


@staff_member_required
def impression(request):
    """Configurateur : formulaire + aperçu du document en iframe."""
    opts = Options.depuis(request.GET)
    toutes = _toutes_questions()
    choisies = {q.id for q in opts.questions_affichees(toutes)}
    groupes = []
    for g, qs in _par_groupe(toutes):
        groupes.append({
            "groupe": g,
            "titre": str(g) if g else "Questions sans groupe",
            "portee": _portee_libelle(g),
            "questions": [{
                "q": q,
                "affichee": q.id in choisies,
                "reponses": opts.avec_reponses(q),
                "active": _active(q),
            } for q in qs],
        })
    participants = list(_participants_repondants().select_related("code_acces"))
    meta_questions = [{
        "id": q.id, "code": q.code, "libelle": q.libelle, "type": q.type,
        "groupe": str(q.groupe) if q.groupe else "Sans groupe",
        "choix": [{"v": c.valeur, "l": c.libelle} for c in q.choix_liste],
        "sq": [{"id": sq.id, "l": sq.libelle} for sq in q.sq_liste],
        "min": q.min_val, "max": q.max_val,
    } for q in toutes]
    url_doc = reverse("editeur_impression_document")
    query = request.GET.urlencode()
    return render(request, "etude/editeur_impression.html", {
        "opts": opts,
        "groupes": groupes,
        "participants": participants,
        "participants_choisis": (
            {p.pk for p in participants} - opts.participants_exclus
            if opts.participants_exclus is not None else opts.participants or set()
        ),
        "url_document": f"{url_doc}?{query}" if query else url_doc,
        "url_base_document": url_doc,
        "choix": {nom: valeurs for nom, valeurs in _CHOIX_VALIDES.items()},
        "meta_questions": meta_questions,
        "filtres": opts.filtres,
        "filtre": filtrer_participants(opts, toutes),
    })

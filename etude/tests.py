"""
Tests bout-en-bout du nouveau modèle : la boucle tire des GROUPES.

Couverture : accès (codes/liens) → consentement → profil (une fois) → tirage
d'un groupe → pagination par saut_de_page → clôture du groupe + compteur +
réponses → média protégé → tirage suivant excluant les groupes faits →
épuisement → fin. Plus : sélection, max_groupes, export CSV, éditeur, config.

Sous test, DEBUG=False : media_question renvoie l'en-tête X-Accel-Redirect
(pas besoin de fichier réel sur disque).
"""
from __future__ import annotations

import csv
import io
import json
import tempfile

from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .admin import PassageAdmin
from .models import (
    Choix, CodeAcces, Configuration, Groupe, Media,
    Participant, Passage, Question, Reponse, ReponseProfil, SousQuestion,
)
from .selection import tirer_groupe


def _groupe(titre="G", portee=Groupe.STANDARD, **kw):
    return Groupe.objects.create(titre=titre, portee=portee, **kw)


def _question(groupe, code, type=Question.TEXTE, **kw):
    return Question.objects.create(groupe=groupe, code=code, libelle=code, type=type, **kw)


class AccesTest(TestCase):
    def setUp(self):
        self.code = CodeAcces.objects.create(code="entree-1")

    def test_gate(self):
        r = self.client.post(reverse("acces"), {"code": "mauvais"})
        self.assertContains(r, "incorrect")
        self.assertEqual(Participant.objects.count(), 0)
        r = self.client.post(reverse("acces"), {"code": "entree-1"})
        self.assertRedirects(r, reverse("index"))
        self.code.refresh_from_db()
        self.assertEqual(self.client.session["jeton"], self.code.participant.jeton)

    def test_lien_individuel_restaure(self):
        self.client.get(reverse("acces_lien", args=["entree-1"]))
        self.code.refresh_from_db()
        autre = self.client.__class__()
        autre.get(reverse("acces_lien", args=["entree-1"]))
        self.assertEqual(autre.session["jeton"], self.code.participant.jeton)
        self.assertEqual(Participant.objects.count(), 1)

    def test_lien_collectif(self):
        col = CodeAcces.objects.create(code="ouvert", collectif=True)
        c1, c2 = self.client.__class__(), self.client.__class__()
        c1.get(reverse("acces_lien", args=["ouvert"]))
        c2.get(reverse("acces_lien", args=["ouvert"]))
        self.assertNotEqual(c1.session["jeton"], c2.session["jeton"])
        self.assertEqual(Participant.objects.count(), 2)
        col.refresh_from_db()
        self.assertIsNone(col.participant)

    def test_lien_invalide(self):
        r = self.client.get(reverse("acces_lien", args=["inconnu"]))
        self.assertContains(r, "invalide")


class SauvegardeTest(TestCase):
    def test_archive_contient_base_et_medias(self):
        import os, zipfile
        from io import StringIO
        from django.core.management import call_command
        with tempfile.TemporaryDirectory() as tmp:
            media = os.path.join(tmp, "media", "videos")
            os.makedirs(media)
            with open(os.path.join(media, "x.mp4"), "wb") as f:
                f.write(b"x")
            with override_settings(MEDIA_ROOT=os.path.join(tmp, "media")):
                call_command("sauvegarde", sortie=os.path.join(tmp, "out"), stdout=StringIO())
            zips = [f for f in os.listdir(os.path.join(tmp, "out")) if f.endswith(".zip")]
            self.assertEqual(len(zips), 1)
            with zipfile.ZipFile(os.path.join(tmp, "out", zips[0])) as z:
                noms = z.namelist()
                self.assertIn("base/db.sqlite3", noms)
                self.assertTrue(any(n.endswith("videos/x.mp4") for n in noms))


class ThrottleAccesTest(TestCase):
    """Limitation des tentatives de code : par session (principal) + IP (garde-fou)."""

    def setUp(self):
        cache.clear()
        CodeAcces.objects.create(code="bon")

    def tearDown(self):
        cache.clear()  # cache partagé par process : ne pas polluer les autres tests

    @override_settings(ACCES_MAX_SESSION=3, ACCES_MAX_IP=10000)
    def test_blocage_par_session(self):
        for _ in range(3):
            self.client.post(reverse("acces"), {"code": "mauvais"})  # seuil atteint
        r = self.client.post(reverse("acces"), {"code": "mauvais"})
        self.assertContains(r, "Trop de tentatives")
        r = self.client.post(reverse("acces"), {"code": "bon"})  # bon code refusé aussi
        self.assertContains(r, "Trop de tentatives")
        self.assertEqual(Participant.objects.count(), 0)

    @override_settings(ACCES_MAX_SESSION=10000, ACCES_MAX_IP=3)
    def test_garde_fou_ip_n_affecte_pas_un_seul_participant(self):
        # 3 navigateurs distincts (même IP) échouent → l'IP atteint le garde-fou.
        for _ in range(3):
            self.client_class().post(reverse("acces"), {"code": "mauvais"})
        # Un 4e navigateur, même avec un bon code, est arrêté par le garde-fou IP.
        r = self.client_class().post(reverse("acces"), {"code": "bon"})
        self.assertContains(r, "Trop de tentatives")

    @override_settings(ACCES_MAX_SESSION=3, ACCES_MAX_IP=10000)
    def test_succes_reinitialise(self):
        for _ in range(2):
            self.client.post(reverse("acces"), {"code": "mauvais"})
        r = self.client.post(reverse("acces"), {"code": "bon"})  # succès → reset
        self.assertRedirects(r, reverse("index"))


class ParcoursTest(TestCase):
    def setUp(self):
        CodeAcces.objects.create(code="e")
        self.g1 = _groupe("Groupe A", ordre=0)
        self.q1 = _question(self.g1, "a1", obligatoire=True)
        self.g2 = _groupe("Groupe B", ordre=1)
        self.q2 = _question(self.g2, "b1", obligatoire=True)

    def _entrer(self):
        self.client.post(reverse("acces"), {"code": "e"})
        self.client.post(reverse("index"))  # consentement → profil → tache

    def test_boucle_groupes(self):
        # Sans accès, le consentement renvoie à la barrière.
        self.assertRedirects(self.client.get(reverse("index")), reverse("acces"))

        self._entrer()
        # Pas de groupe profil → consentement mène directement à la tâche.
        participant = Participant.objects.get(jeton=self.client.session["jeton"])

        # 1er groupe tiré.
        r = self.client.get(reverse("tache"))
        self.assertEqual(r.status_code, 200)
        passage = participant.passages.get(fin__isnull=True)
        premier = passage.groupe
        question = premier.questions.first()

        # Soumission (groupe à une page) → clôture + compteur + réponse.
        r = self.client.post(reverse("soumettre"), {f"q_{question.id}": "ok"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Continuer")  # il reste un groupe
        passage.refresh_from_db(); premier.refresh_from_db()
        self.assertIsNotNone(passage.fin)
        self.assertEqual(premier.nb_evaluations, 1)
        self.assertEqual(passage.reponses.get(question=question).valeur, "ok")

        # 2e tirage : exclut le groupe déjà fait.
        r = self.client.get(reverse("tache"))
        nouveau = participant.passages.get(fin__isnull=True).groupe
        self.assertNotEqual(nouveau, premier)

        # On termine le second → plus de groupe → fin.
        q2 = nouveau.questions.first()
        self.client.post(reverse("soumettre"), {f"q_{q2.id}": "ok"})
        self.assertRedirects(self.client.get(reverse("tache")), reverse("fin"))

    def test_obligatoire_manquant(self):
        self._entrer()
        self.client.get(reverse("tache"))
        r = self.client.post(reverse("soumettre"), {})
        self.assertContains(r, "obligatoires")
        self.assertEqual(Reponse.objects.count(), 0)
        self.assertFalse(Passage.objects.filter(fin__isnull=False).exists())

    def test_groupe_sans_question_ne_casse_pas(self):
        """Un groupe sans question active se rend et se clôt sans erreur."""
        Question.objects.all().delete()  # g1/g2 deviennent vides
        self._entrer()
        r = self.client.get(reverse("tache"))
        self.assertEqual(r.status_code, 200)
        r = self.client.post(reverse("soumettre"), {})
        self.assertEqual(r.status_code, 200)  # groupe clôturé, page Continuer/Arrêter
        self.assertTrue(Passage.objects.filter(fin__isnull=False).exists())


class PaginationTest(TestCase):
    """Les écrans (saut_de_page) sont gérés côté client ; le groupe est posté en une fois."""

    def setUp(self):
        CodeAcces.objects.create(code="e")
        self.g = _groupe("G", ordre=0, inclure_tirage=True)
        self.qa = _question(self.g, "a", obligatoire=True, ordre=0)
        self.qb = _question(self.g, "b", obligatoire=True, ordre=1, saut_de_page=True)

    def test_marqueur_ecran_et_soumission_unique(self):
        self.client.post(reverse("acces"), {"code": "e"})
        self.client.post(reverse("index"))
        # La page rend les deux questions, avec un marqueur de saut d'écran sur qb.
        r = self.client.get(reverse("tache"))
        html = r.content.decode()
        self.assertIn(f'name="q_{self.qa.id}"', html)
        self.assertIn(f'name="q_{self.qb.id}"', html)
        self.assertIn('data-break="1"', html)
        # Tout le groupe posté d'un coup → clôture + deux réponses.
        r = self.client.post(reverse("soumettre"), {f"q_{self.qa.id}": "1", f"q_{self.qb.id}": "2"})
        self.assertEqual(r.status_code, 200)
        self.g.refresh_from_db()
        self.assertEqual(self.g.nb_evaluations, 1)
        passage = Passage.objects.get()
        self.assertEqual({r.question.code: r.valeur for r in passage.reponses.all()},
                         {"a": "1", "b": "2"})


class ChoixValeurTest(TestCase):
    def test_valeur_reprend_le_libelle_si_vide(self):
        g = _groupe("G")
        q = _question(g, "q", type=Question.CHOIX)
        c = Choix.objects.create(question=q, libelle="Manger")  # valeur laissée vide
        self.assertEqual(c.valeur, "Manger")
        c2 = Choix.objects.create(question=q, valeur="AO01", libelle="Socializer")
        self.assertEqual(c2.valeur, "AO01")  # valeur explicite conservée


class ValidationTest(TestCase):
    """Intégrité des données : valeurs hors bornes / hors liste refusées."""

    def setUp(self):
        CodeAcces.objects.create(code="e")
        self.g = _groupe("G", ordre=0)
        self.ech = _question(self.g, "ech", type=Question.ECHELLE, obligatoire=True, ordre=0,
                             min_val=1, max_val=5)
        self.ch = _question(self.g, "ch", type=Question.CHOIX, obligatoire=True, ordre=1)
        for v in ("a", "b"):
            Choix.objects.create(question=self.ch, valeur=v, libelle=v.upper())

    def _entrer_tache(self):
        self.client.post(reverse("acces"), {"code": "e"})
        self.client.post(reverse("index"))
        self.client.get(reverse("tache"))

    def _poste(self, **extra):
        data = {f"q_{self.ech.id}": "3", f"q_{self.ch.id}": "a"}
        data.update(extra)
        return self.client.post(reverse("soumettre"), data)

    def test_echelle_hors_bornes_refusee(self):
        self._entrer_tache()
        r = self._poste(**{f"q_{self.ech.id}": "9"})  # max 5
        self.assertContains(r, "hors bornes")
        self.assertEqual(Reponse.objects.count(), 0)

    def test_echelle_non_numerique_refusee(self):
        self._entrer_tache()
        r = self._poste(**{f"q_{self.ech.id}": "abc"})
        self.assertContains(r, "invalide")
        self.assertEqual(Reponse.objects.count(), 0)

    def test_choix_hors_liste_refuse(self):
        self._entrer_tache()
        r = self._poste(**{f"q_{self.ch.id}": "zzz"})
        self.assertContains(r, "invalide")
        self.assertEqual(Reponse.objects.count(), 0)

    def test_valeurs_valides_acceptees(self):
        self._entrer_tache()
        r = self._poste()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Reponse.objects.filter(question=self.ech).first().valeur, "3")


class MatriceTest(TestCase):
    def setUp(self):
        CodeAcces.objects.create(code="e")
        self.g = _groupe("G", ordre=0)
        self.qm = _question(self.g, "roles", type=Question.MATRICE, obligatoire=True)
        for v, l in [("AO01", "Socializer"), ("AO02", "Achiever")]:
            Choix.objects.create(question=self.qm, valeur=v, libelle=l)
        self.sq1 = SousQuestion.objects.create(question=self.qm, code="BLUE_role", libelle="BLUE")
        self.sq2 = SousQuestion.objects.create(question=self.qm, code="PINK_role", libelle="PINK")

    def test_matrice_une_reponse_par_ligne(self):
        self.client.post(reverse("acces"), {"code": "e"})
        self.client.post(reverse("index"))
        self.client.get(reverse("tache"))
        # Manque une ligne → refus, rien stocké.
        r = self.client.post(reverse("soumettre"), {f"q_{self.qm.id}_sq_{self.sq1.id}": "AO01"})
        self.assertContains(r, "obligatoires")
        self.assertEqual(Reponse.objects.count(), 0)
        # Les deux lignes → deux réponses, une par sous-question.
        self.client.post(reverse("soumettre"), {
            f"q_{self.qm.id}_sq_{self.sq1.id}": "AO01",
            f"q_{self.qm.id}_sq_{self.sq2.id}": "AO02",
        })
        passage = Passage.objects.get()
        reps = {r.sous_question.code: r.valeur for r in passage.reponses.all()}
        self.assertEqual(reps, {"BLUE_role": "AO01", "PINK_role": "AO02"})

    def test_export_matrice_colonnes_par_sous_question(self):
        p = Participant.objects.create(jeton="j", consentement=True)
        passage = Passage.objects.create(participant=p, groupe=self.g, fin=timezone.now())
        Reponse.objects.create(passage=passage, question=self.qm, sous_question=self.sq1, valeur="AO01")
        Reponse.objects.create(passage=passage, question=self.qm, sous_question=self.sq2, valeur="AO02")
        resp = PassageAdmin(Passage, None).exporter_csv(None, Passage.objects.all())
        rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8"))))
        d = dict(zip(rows[0], rows[1]))
        self.assertIn("BLUE_role", rows[0])
        self.assertIn("PINK_role", rows[0])
        self.assertEqual(d["BLUE_role"], "AO01")
        self.assertEqual(d["PINK_role"], "AO02")


class TypesDiversTest(TestCase):
    """Cartes (multiple) et drag&drop : valeurs jointes par |."""

    def setUp(self):
        CodeAcces.objects.create(code="e")
        self.g = _groupe("G", ordre=0)
        self.qc = _question(self.g, "cartes", type=Question.CARTES, choix_multiple=True, obligatoire=True)
        for v in ("a", "b", "c"):
            Choix.objects.create(question=self.qc, valeur=v, libelle=v.upper())
        self.qd = _question(self.g, "rang", type=Question.DRAGDROP, obligatoire=True, ordre=1)
        for v in ("x", "y"):
            Choix.objects.create(question=self.qd, valeur=v, libelle=v.upper())

    def test_valeurs_jointes(self):
        self.client.post(reverse("acces"), {"code": "e"})
        self.client.post(reverse("index"))
        self.client.get(reverse("tache"))
        self.client.post(reverse("soumettre"), {
            f"q_{self.qc.id}": ["a", "c"],   # cartes multiples
            f"q_{self.qd.id}": "y|x",         # classement (champ caché)
        })
        passage = Passage.objects.get()
        reps = {r.question.code: r.valeur for r in passage.reponses.all()}
        self.assertEqual(reps["cartes"], "a|c")
        self.assertEqual(reps["rang"], "y|x")

    def test_dragdrop_boutons_clavier_rendus(self):
        self.client.post(reverse("acces"), {"code": "e"})
        self.client.post(reverse("index"))
        h = self.client.get(reverse("tache")).content.decode()
        self.assertIn("dd-monter", h)
        self.assertIn("dd-descendre", h)
        self.assertIn('aria-label="Monter', h)
        self.assertIn('aria-label="Descendre', h)


class ProfilTest(TestCase):
    def setUp(self):
        CodeAcces.objects.create(code="e")
        self.gp = _groupe("Profil", portee=Groupe.PROFIL, ordre=0)
        self.age = _question(self.gp, "age", obligatoire=True)
        self.gs = _groupe("Standard", ordre=1)
        self.qs = _question(self.gs, "s1", obligatoire=True)

    def _entrer(self):
        self.client.post(reverse("acces"), {"code": "e"})
        self.client.post(reverse("index"))

    def test_profil_une_fois(self):
        self._entrer()
        r = self.client.get(reverse("profil"))
        self.assertContains(r, "age")
        r = self.client.post(reverse("soumettre_profil"), {f"q_{self.age.id}": "30"})
        self.assertRedirects(r, reverse("tache"))
        participant = Participant.objects.get(jeton=self.client.session["jeton"])
        self.assertEqual(participant.reponses_profil.get(question=self.age).valeur, "30")
        # Déjà rempli → profil saute à la tâche.
        self.assertRedirects(self.client.get(reverse("profil")), reverse("tache"))
        # Le groupe tiré (standard) ne contient pas la question de profil.
        r = self.client.get(reverse("tache"))
        self.assertNotContains(r, f'name="q_{self.age.id}"')
        self.assertContains(r, f'name="q_{self.qs.id}"')


class SelectionTest(TestCase):
    def setUp(self):
        self.p = Participant.objects.create(jeton="j", consentement=True)

    def test_exclut_faits_et_non_standard(self):
        g1 = _groupe("A")
        g2 = _groupe("B")
        _groupe("Profil", portee=Groupe.PROFIL)            # exclu : profil
        _groupe("Off", inclure_tirage=False)               # exclu : hors tirage
        _groupe("Inactif", active=False)                   # exclu : inactif
        # Marque g1 comme fait.
        Passage.objects.create(participant=self.p, groupe=g1, fin=timezone.now())
        tire = tirer_groupe(self.p)
        self.assertEqual(tire, g2)
        Passage.objects.create(participant=self.p, groupe=g2, fin=timezone.now())
        self.assertIsNone(tirer_groupe(self.p))

    def test_ordre_fixe(self):
        cfg = Configuration.charger(); cfg.ordre_groupes_aleatoire = False; cfg.save()
        gb = _groupe("B", ordre=2)
        ga = _groupe("A", ordre=1)
        self.assertEqual(tirer_groupe(self.p), ga)  # plus petit ordre d'abord


class MaxGroupesTest(TestCase):
    def setUp(self):
        CodeAcces.objects.create(code="e")
        cfg = Configuration.charger(); cfg.max_groupes = 1; cfg.save()
        self.g1 = _groupe("A", ordre=0); _question(self.g1, "a1", obligatoire=False)
        self.g2 = _groupe("B", ordre=1); _question(self.g2, "b1", obligatoire=False)

    def test_limite(self):
        self.client.post(reverse("acces"), {"code": "e"})
        self.client.post(reverse("index"))
        self.client.get(reverse("tache"))
        q = Passage.objects.get().groupe.questions.first()
        self.client.post(reverse("soumettre"), {f"q_{q.id}": "x"})
        # 1 groupe fait, max=1 → la tâche redirige vers la fin.
        self.assertRedirects(self.client.get(reverse("tache")), reverse("fin"))


class MediaTest(TestCase):
    def setUp(self):
        CodeAcces.objects.create(code="e")
        self.gm = Media.objects.create(code="gv", type_media="video", fichier="videos/g.mp4")
        self.g = _groupe("A", ordre=0, inclure_tirage=True, media=self.gm)  # vidéo de groupe
        self.m = Media.objects.create(code="m1", type_media="audio", fichier="medias/a.mp3")
        self.q = _question(self.g, "a1", obligatoire=False, media=self.m)
        # Média rattaché à un AUTRE groupe, hors tirage (jamais le groupe en cours).
        self.g2 = _groupe("B", ordre=1, inclure_tirage=False)
        self.m2 = Media.objects.create(code="m2", fichier="medias/b.mp4")
        _question(self.g2, "b1", media=self.m2)

    def test_media_autorise_et_refuse(self):
        self.client.post(reverse("acces"), {"code": "e"})
        self.client.post(reverse("index"))
        self.client.get(reverse("tache"))  # ouvre un passage sur g (seul tirable)
        # Vidéo du groupe en cours : autorisée.
        rg = self.client.get(reverse("media_question", args=["fichier", "gv"]))
        self.assertEqual(rg.status_code, 200)
        self.assertEqual(rg["X-Accel-Redirect"], "/media-protege/videos/g.mp4")
        # Média d'une question du groupe en cours : autorisé.
        self.assertEqual(self.client.get(reverse("media_question", args=["fichier", "m1"])).status_code, 200)
        # Média d'un autre groupe : refusé.
        self.assertEqual(self.client.get(reverse("media_question", args=["fichier", "m2"])).status_code, 403)

    def test_media_sans_passage(self):
        self.assertEqual(self.client.get(reverse("media_question", args=["fichier", "gv"])).status_code, 403)


class ExportTest(TestCase):
    def test_export_large(self):
        gp = _groupe("Profil", portee=Groupe.PROFIL, ordre=0)
        age = _question(gp, "age")
        gs = _groupe("Standard", ordre=1)
        s1 = _question(gs, "s1")
        p = Participant.objects.create(jeton="jeton-x", consentement=True)
        ReponseProfil.objects.create(participant=p, question=age, valeur="42")
        passage = Passage.objects.create(participant=p, groupe=gs, fin=timezone.now())
        Reponse.objects.create(passage=passage, question=s1, valeur="oui")

        resp = PassageAdmin(Passage, None).exporter_csv(None, Passage.objects.all())
        rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8"))))
        entete, ligne = rows[0], rows[1]
        self.assertEqual(entete, [
            "id_passage", "jeton_participant", "consentement",
            "code_groupe", "debut", "fin", "age", "s1",
        ])
        d = dict(zip(entete, ligne))
        self.assertEqual(d["jeton_participant"], "jeton-x")
        self.assertEqual(d["code_groupe"], "Standard")
        self.assertEqual(d["age"], "42")   # profil recopié
        self.assertEqual(d["s1"], "oui")


class ConfigurationTest(TestCase):
    def test_singleton_et_neutre(self):
        a = Configuration.charger(); b = Configuration.charger()
        self.assertEqual(a.pk, b.pk)
        self.assertEqual(Configuration.objects.count(), 1)
        for t in (a.nom_etude, a.titre_accueil, a.description):
            self.assertNotIn("percept", t.lower())

    def test_textes_personnalises(self):
        cfg = Configuration.charger()
        cfg.nom_etude = "Sondage X"; cfg.titre_accueil = "Salut"; cfg.save()
        CodeAcces.objects.create(code="e")
        self.client.post(reverse("acces"), {"code": "e"})
        r = self.client.get(reverse("index"))
        self.assertContains(r, "Sondage X")
        self.assertContains(r, "Salut")


class EditeurTest(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user("chef", password="x", is_staff=True)
        self.client.force_login(self.staff)

    def test_reserve_au_staff(self):
        anon = self.client.__class__()
        r = anon.get(reverse("editeur"))
        self.assertEqual(r.status_code, 302)
        self.assertIn("/admin/login", r["Location"])

    def test_creer_groupe_et_reordonner(self):
        r = self.client.post(reverse("editeur_groupe"),
                             data=json.dumps({"titre": "G", "portee": "profil"}),
                             content_type="application/json")
        gid = r.json()["id"]
        g = Groupe.objects.get(pk=gid)
        self.assertEqual(g.portee, "profil")
        qa = _question(g, "a", ordre=0)
        qb = _question(g, "b", ordre=1)
        self.client.post(reverse("editeur_ordre"),
                         data=json.dumps({"groupes": [{"id": gid, "questions": [qb.id, qa.id]}], "sans_groupe": []}),
                         content_type="application/json")
        qa.refresh_from_db(); qb.refresh_from_db()
        self.assertEqual((qb.ordre, qa.ordre), (0, 1))

    def test_dupliquer_question(self):
        g = _groupe("G")
        q = _question(g, "orig", type=Question.CHOIX)
        Choix.objects.create(question=q, valeur="a", libelle="A")
        Choix.objects.create(question=q, valeur="b", libelle="B")
        SousQuestion.objects.create(question=q, code="sq1", libelle="L1")
        r = self.client.post(reverse("editeur_question_dupliquer", args=[q.id]),
                             data="{}", content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Question.objects.filter(groupe=g).count(), 2)
        copie = Question.objects.exclude(pk=q.id).get(groupe=g)
        self.assertEqual(copie.code, "orig-copie")
        self.assertEqual(copie.choix.count(), 2)
        self.assertEqual(copie.sous_questions.count(), 1)
        self.assertTrue(copie.sous_questions.first().code.startswith("sq1-copie"))

    def test_dupliquer_deux_fois_codes_uniques_et_bornes(self):
        g = _groupe("G")
        q = _question(g, "x" * 38, type=Question.TEXTE)  # proche du max (40)
        for _ in range(2):
            self.client.post(reverse("editeur_question_dupliquer", args=[q.id]),
                             data="{}", content_type="application/json")
        codes = list(Question.objects.filter(groupe=g).values_list("code", flat=True))
        self.assertEqual(len(codes), len(set(codes)))           # tous distincts
        self.assertTrue(all(len(c) <= 40 for c in codes))       # max_length respecté

    def test_dupliquer_groupe(self):
        g = _groupe("Groupe A", portee=Groupe.STANDARD)
        _question(g, "a", type=Question.TEXTE)
        _question(g, "b", type=Question.TEXTE)
        r = self.client.post(reverse("editeur_groupe_dupliquer", args=[g.id]),
                             data="{}", content_type="application/json")
        self.assertEqual(r.status_code, 200)
        copie = Groupe.objects.get(pk=r.json()["id"])
        self.assertEqual(copie.titre, "Groupe A (copie)")
        self.assertEqual(copie.questions.count(), 2)
        # Codes des questions copiées uniques.
        self.assertEqual(Question.objects.filter(code__startswith="a-copie").count(), 1)

    def test_toggle_saut_de_page(self):
        g = _groupe("G"); q = _question(g, "a")
        self.client.post(reverse("editeur_question"),
                         data=json.dumps({"id": q.id, "saut_de_page": True}),
                         content_type="application/json")
        q.refresh_from_db()
        self.assertTrue(q.saut_de_page)

    def test_suppression_protegee(self):
        g = _groupe("G"); q = _question(g, "a")
        p = Participant.objects.create(jeton="j")
        passage = Passage.objects.create(participant=p, groupe=g, fin=timezone.now())
        Reponse.objects.create(passage=passage, question=q, valeur="v")
        r = self.client.post(reverse("editeur_question_supprimer", args=[q.id]),
                             data="{}", content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertTrue(Question.objects.filter(pk=q.id).exists())


class EditeurSitePagesTest(TestCase):
    """Construction dans l'interface du site (sans /admin)."""

    def setUp(self):
        self.staff = User.objects.create_user("chef", password="x", is_staff=True)
        self.client.force_login(self.staff)
        self.g = _groupe("G", ordre=0)

    def test_pages_reservees_au_staff(self):
        anon = self.client.__class__()
        for nom in ("editeur_question_nouveau", "editeur_medias", "editeur_parametres"):
            r = anon.get(reverse(nom))
            self.assertIn("/admin/login", r["Location"])

    def test_creer_question_avec_choix(self):
        r = self.client.post(reverse("editeur_question_nouveau"), {
            "groupe": self.g.id, "code": "q_new", "libelle": "Nouvelle", "type": "choix",
            "ordre": 0,
            "choix-TOTAL_FORMS": "2", "choix-INITIAL_FORMS": "0",
            "choix-MIN_NUM_FORMS": "0", "choix-MAX_NUM_FORMS": "1000",
            "choix-0-ordre": "0", "choix-0-valeur": "o", "choix-0-libelle": "Oui",
            "choix-1-ordre": "1", "choix-1-valeur": "n", "choix-1-libelle": "Non",
            "sousq-TOTAL_FORMS": "0", "sousq-INITIAL_FORMS": "0",
            "sousq-MIN_NUM_FORMS": "0", "sousq-MAX_NUM_FORMS": "1000",
        })
        self.assertRedirects(r, reverse("editeur"))
        q = Question.objects.get(code="q_new")
        self.assertEqual(q.groupe_id, self.g.id)
        self.assertEqual(q.choix.count(), 2)

    def test_televerser_media(self):
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                import os
                f = SimpleUploadedFile("Mon Clip.mp4", b"\x00\x01donnees", content_type="video/mp4")
                vtt = SimpleUploadedFile("st.vtt", b"WEBVTT\n", content_type="text/vtt")
                r = self.client.post(reverse("editeur_medias"),
                                     {"televerser": "1", "fichier": f, "vtt": vtt, "code": "", "titre": ""})
                self.assertRedirects(r, reverse("editeur_medias"))
                m = Media.objects.get()
                self.assertEqual(m.type_media, "video")
                self.assertEqual(m.code, "mon-clip")           # dérivé du nom
                self.assertTrue(m.fichier.startswith("videos/"))
                self.assertTrue(m.vtt.startswith("soustitres/"))
                self.assertTrue(os.path.exists(os.path.join(tmp, m.fichier)))

    def test_televerser_audio_detecte(self):
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                f = SimpleUploadedFile("son.mp3", b"\x00\x01", content_type="audio/mpeg")
                self.client.post(reverse("editeur_medias"), {"televerser": "1", "fichier": f})
                m = Media.objects.get()
                self.assertEqual(m.type_media, "audio")
                self.assertTrue(m.fichier.startswith("audios/"))

    def test_suppression_media_efface_le_fichier(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                f = SimpleUploadedFile("clip.mp4", b"x", content_type="video/mp4")
                self.client.post(reverse("editeur_medias"), {"televerser": "1", "fichier": f})
                m = Media.objects.get()
                chemin = os.path.join(tmp, m.fichier)
                self.assertTrue(os.path.exists(chemin))
                self.client.post(reverse("editeur_media_supprimer", args=[m.id]))
                self.assertFalse(Media.objects.filter(pk=m.id).exists())
                self.assertFalse(os.path.exists(chemin))  # fichier disque effacé

    def test_fichier_partage_non_efface(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            with override_settings(MEDIA_ROOT=tmp):
                os.makedirs(os.path.join(tmp, "videos"))
                with open(os.path.join(tmp, "videos", "partage.mp4"), "wb") as fh:
                    fh.write(b"x")
                m1 = Media.objects.create(code="a", fichier="videos/partage.mp4")
                Media.objects.create(code="b", fichier="videos/partage.mp4")  # même fichier
                m1.delete()
                # Un autre Média l'utilise encore → fichier conservé.
                self.assertTrue(os.path.exists(os.path.join(tmp, "videos", "partage.mp4")))

    def test_section_options_visible_pour_classement(self):
        # Régression : la section Options doit être autorisée pour dragdrop
        # (sinon impossible d'ajouter les éléments à classer).
        h = self.client.get(reverse("editeur_question_nouveau")).content.decode()
        self.assertIn('data-types="choix cartes matrice dragdrop"', h)

    def test_resultats_et_exports(self):
        from django.utils import timezone
        # Données : un participant avec profil + un passage terminé.
        gp = _groupe("Profil", portee=Groupe.PROFIL, ordre=0)
        age = _question(gp, "age", type=Question.TEXTE)
        gs = _groupe("Standard", ordre=1)
        s1 = _question(gs, "s1", type=Question.TEXTE)
        p = Participant.objects.create(jeton="jeton-r", consentement=True)
        ReponseProfil.objects.create(participant=p, question=age, valeur="40")
        passage = Passage.objects.create(participant=p, groupe=gs, fin=timezone.now())
        Reponse.objects.create(passage=passage, question=s1, valeur="oui")

        # Page de résultats (staff).
        r = self.client.get(reverse("editeur_resultats"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Résultats")

        # Export passages : une ligne de données.
        rp = self.client.get(reverse("editeur_export_passages"))
        self.assertEqual(rp["Content-Type"], "text/csv")
        lignes = rp.content.decode("utf-8").splitlines()
        self.assertIn("age", lignes[0]); self.assertIn("s1", lignes[0])
        self.assertEqual(len(lignes), 2)

        # Export participants : une ligne par participant.
        rpa = self.client.get(reverse("editeur_export_participants"))
        rows = list(csv.reader(io.StringIO(rpa.content.decode("utf-8"))))
        self.assertEqual(rows[0], ["jeton_participant", "consentement", "cree_le", "nb_groupes_repondus", "age"])
        d = dict(zip(rows[0], rows[1]))
        self.assertEqual(d["jeton_participant"], "jeton-r")
        self.assertEqual(d["age"], "40")
        self.assertEqual(d["nb_groupes_repondus"], "1")

    def test_resultats_reserve_au_staff(self):
        anon = self.client.__class__()
        for nom in ("editeur_resultats", "editeur_export_passages", "editeur_export_participants"):
            self.assertIn("/admin/login", anon.get(reverse(nom))["Location"])

    def test_creer_media_et_parametres(self):
        self.client.post(reverse("editeur_medias"), {
            "code": "v1", "type_media": "video", "fichier": "videos/x.mp4", "titre": "", "vtt": "",
        })
        self.assertTrue(Media.objects.filter(code="v1").exists())
        self.client.post(reverse("editeur_parametres"), {
            "nom_etude": "Mon étude", "titre_accueil": "Salut",
            "description": "desc", "bouton_consentement": "Go",
            "intro_profil": "", "texte_remerciement": "Merci",
            # La page « continuer / arrêter » : champs obligatoires, repostés tels
            # quels par le vrai formulaire (pré-remplis depuis l'instance).
            "continuer_titre": "Noté", "continuer_texte_suite": "Continuer ?",
            "continuer_bouton_continuer": "Continuer", "continuer_bouton_arreter": "Arrêter",
            "continuer_texte_fin": "Fini", "continuer_bouton_terminer": "Terminer",
            "ordre_groupes_aleatoire": "on", "max_groupes": "0",
        })
        Configuration.charger().refresh_from_db()
        self.assertEqual(Configuration.charger().nom_etude, "Mon étude")


class ImpressionTest(TestCase):
    """Édition imprimable : configurateur + document (vierge, agrégé, individuel)."""

    def setUp(self):
        self.staff = User.objects.create_user("chef", password="x", is_staff=True)
        self.client.force_login(self.staff)
        self.media = Media.objects.create(code="clip-1", titre="Extrait", fichier="videos/clip.mp4")
        self.gp = _groupe("Profil", portee=Groupe.PROFIL, ordre=0)
        self.age = _question(self.gp, "age", type=Question.CHOIX)
        Choix.objects.create(question=self.age, valeur="jeune", libelle="18-25 ans")
        Choix.objects.create(question=self.age, valeur="vieux", libelle="26 ans et plus")
        self.g = _groupe("Bloc A", ordre=1, consigne="Regardez **bien**.")
        self.ech = _question(self.g, "clarte", type=Question.ECHELLE, min_val=1, max_val=5,
                             label_min="Pas clair", label_max="Très clair", media=self.media)
        self.mat = _question(self.g, "mat", type=Question.MATRICE)
        for v in ("oui", "non"):
            Choix.objects.create(question=self.mat, valeur=v, libelle=v.capitalize())
        self.sq1 = SousQuestion.objects.create(question=self.mat, code="mat_l1", libelle="Ligne 1")
        self.sq2 = SousQuestion.objects.create(question=self.mat, code="mat_l2", libelle="Ligne 2")
        self.dd = _question(self.g, "rang", type=Question.DRAGDROP)
        for v in ("a", "b", "c"):
            Choix.objects.create(question=self.dd, valeur=v, libelle=f"Item {v.upper()}")
        self.txt = _question(self.g, "avis", type=Question.LONGTEXT)
        self.vieille = _question(self.g, "obsolete", type=Question.TEXTE, active=False)

        self.p1 = Participant.objects.create(jeton="jeton-un-0001", consentement=True)
        self.p2 = Participant.objects.create(jeton="jeton-deux-002", consentement=True)
        CodeAcces.objects.create(code="code-secret-xyz", participant=self.p1)
        ReponseProfil.objects.create(participant=self.p1, question=self.age, valeur="jeune")
        ReponseProfil.objects.create(participant=self.p2, question=self.age, valeur="jeune")
        for p, ech, l1, rang, avis in ((self.p1, "3", "oui", "a|b|c", "Très bien vu"),
                                       (self.p2, "5", "non", "b|a|c", "Un peu long")):
            pas = Passage.objects.create(participant=p, groupe=self.g, fin=timezone.now())
            Reponse.objects.create(passage=pas, question=self.ech, valeur=ech)
            Reponse.objects.create(passage=pas, question=self.mat, sous_question=self.sq1, valeur=l1)
            Reponse.objects.create(passage=pas, question=self.mat, sous_question=self.sq2, valeur="oui")
            Reponse.objects.create(passage=pas, question=self.dd, valeur=rang)
            Reponse.objects.create(passage=pas, question=self.txt, valeur=avis)
        # Passage non terminé : ignoré.
        p3 = Participant.objects.create(jeton="jeton-trois-03")
        pas = Passage.objects.create(participant=p3, groupe=self.g)
        Reponse.objects.create(passage=pas, question=self.txt, valeur="Brouillon caché")

    def doc(self, **params):
        params.setdefault("c", "1")
        r = self.client.get(reverse("editeur_impression_document"), params)
        self.assertEqual(r.status_code, 200)
        return r.content.decode()

    def test_reserve_au_staff(self):
        anon = self.client.__class__()
        for nom in ("editeur_impression", "editeur_impression_document"):
            self.assertIn("/admin/login", anon.get(reverse(nom))["Location"])

    def test_configurateur(self):
        r = self.client.get(reverse("editeur_impression"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, 'name="q" value="%d" checked' % self.ech.pk, html=False)
        self.assertNotContains(r, 'name="q" value="%d" checked' % self.vieille.pk, html=False)
        self.assertContains(r, "code-secret-xyz")  # repère pour le staff, dans le configurateur seulement
        d = self.client.get(reverse("editeur_impression_document"))
        self.assertEqual(d["X-Frame-Options"], "SAMEORIGIN")

    def test_vierge_par_defaut(self):
        html = self.client.get(reverse("editeur_impression_document")).content.decode()
        for texte in ("clarte", "Pas clair", "Ligne 2", "Item B", "18-25 ans", "<strong>bien</strong>"):
            self.assertIn(texte, html)
        self.assertNotIn("obsolete", html)          # question inactive exclue par défaut
        self.assertIn("clip-1", html)               # encart média
        self.assertNotIn("n = ", html)              # pas de résultats
        self.assertNotIn("Très bien vu", html)

    def test_selection_et_medias(self):
        html = self.doc(q=[self.ech.pk], r=[], medias="aucun")
        self.assertIn("Pas clair", html)
        self.assertNotIn("Item B", html)
        self.assertNotIn("clip-1", html)
        html = self.doc(q="", r="")
        self.assertIn("Aucune question sélectionnée", html)

    def test_agrege(self):
        html = self.doc(principal="agrege", verbatims="0")
        self.assertIn("n = 2", html)
        self.assertIn("Moyenne <strong>4,00</strong>", html)       # (3 + 5) / 2
        self.assertIn("Très bien vu", html)
        self.assertNotIn("Brouillon caché", html)                   # passage non terminé
        self.assertIn("100 %", html)                                 # profil : 2/2 « 18-25 ans »
        self.assertIn("<strong>1,50</strong>", html)                 # rang moyen de A et B

    def test_agrege_limite_verbatims_et_reponses_masquees(self):
        html = self.doc(principal="agrege", verbatims="1")
        self.assertIn("1 autre réponse non affichée", html)
        html = self.doc(principal="agrege", r=[self.ech.pk])
        self.assertNotIn("Très bien vu", html)                       # avis imprimé vierge
        self.assertIn("Moyenne", html)

    def test_individuelles(self):
        html = self.doc(principal="aucun", individuelles="1", p_tous="1")
        self.assertIn("P-jeton-un", html)
        self.assertIn("P-jeton-de", html)
        self.assertNotIn("P-jeton-tr", html)                         # rien de terminé
        self.assertNotIn("code-secret-xyz", html)                    # jamais imprimé
        self.assertIn("Très bien vu", html)
        self.assertIn("18-25 ans", html)                             # libellé, pas la valeur
        html = self.doc(principal="aucun", individuelles="1", p=[self.p2.pk])
        self.assertNotIn("P-jeton-un", html)
        self.assertIn("Un peu long", html)

    def test_individuelles_formulaire(self):
        html = self.doc(principal="aucun", individuelles="1", style_indiv="formulaire", q=[self.ech.pk],
                        p=[self.p1.pk])
        self.assertIn('class="grad coche">3<', html)

    def test_regroupement_par_type(self):
        html = self.doc(regroupement="type")
        self.assertIn("Classement par glisser-déposer", html)
        self.assertIn("Échelle numérique", html)

    # --- Filtre par réponse ---------------------------------------------------
    def _f(self, **critere):
        return json.dumps(critere)

    def test_filtre_par_type(self):
        cas = [
            (self._f(q=self.mat.pk, sq=self.sq1.pk, v=["oui"]), "P-jeton-un"),   # matrice
            (self._f(q=self.ech.pk, min=4, max=5), "P-jeton-de"),               # échelle
            (self._f(q=self.dd.pk, item="a", rang=1), "P-jeton-un"),            # classement
            (self._f(q=self.txt.pk, texte="LONG"), "P-jeton-de"),               # texte (casse ignorée)
        ]
        for f, attendu in cas:
            html = self.doc(principal="aucun", individuelles="1", f=f)
            self.assertIn(attendu, html, f)
            autre = "P-jeton-de" if attendu == "P-jeton-un" else "P-jeton-un"
            self.assertNotIn(autre, html, f)
            self.assertIn("1</strong> participant retenu sur 2", html)

    def test_filtre_cumule_et_agrege(self):
        html = self.doc(principal="agrege", verbatims="0",
                        f=[self._f(q=self.age.pk, v=["jeune"]), self._f(q=self.txt.pk, texte="long")])
        self.assertIn("tous les critères à la fois", html)
        self.assertIn("Un peu long", html)
        self.assertNotIn("Très bien vu", html)                     # p1 exclu des agrégats
        self.assertIn("Moyenne <strong>5,00</strong>", html)       # seule l'échelle de p2

    def test_filtre_invalide_ignore(self):
        html = self.doc(principal="aucun", individuelles="1",
                        f=[self._f(q=99999, v=["x"]), "pas du json", self._f(q=self.age.pk, v=["inconnue"])])
        self.assertNotIn("Filtre appliqué", html)
        self.assertIn("P-jeton-un", html)
        self.assertIn("P-jeton-de", html)

    def test_configurateur_restaure_les_criteres(self):
        f = self._f(q=self.ech.pk, min=4, max=5)
        r = self.client.get(reverse("editeur_impression"), {"c": "1", "f": f})
        self.assertContains(r, 'id="filtres-init"')
        self.assertContains(r, "correspond au filtre")

    # --- Parcours chronologique ----------------------------------------------
    def test_parcours_chronologique(self):
        g2 = _groupe("Bloc B", ordre=2)
        _question(g2, "b1")
        Passage.objects.create(participant=self.p1, groupe=g2)        # commencé, pas fini
        html = self.doc(principal="aucun", individuelles="1", ordre_indiv="chrono", p=[self.p1.pk])
        self.assertIn("Étape 1 — Bloc A", html)
        self.assertIn("Étape 2 — Bloc B", html)
        self.assertIn("aucune réponse enregistrée", html)
        self.assertIn("dernier groupe commencé mais non terminé", html)
        self.assertLess(html.index("Profil"), html.index("Étape 1"))
        # Bloc B est désormais tirable : p2, qui n'a fait que Bloc A, s'est arrêté avant la fin.
        html = self.doc(principal="aucun", individuelles="1", p=[self.p2.pk])
        self.assertIn("arrêt après 1 groupe", html)
        self.assertIn("Parcours", html)

    def test_parcours_tous_les_groupes(self):
        html = self.doc(principal="aucun", individuelles="1", p=[self.p1.pk])
        self.assertIn("tous les groupes faits", html)

    # --- URL compacte (ligne de requête limitée côté serveur) ---------------
    def test_listes_compactes_inclus_et_exclus(self):
        html = self.doc(q=f"{self.ech.pk}.{self.txt.pk}", r="")
        self.assertIn("Pas clair", html)
        self.assertNotIn("Item B", html)
        # Exclusion : tout sauf le classement, y compris la question inactive.
        html = self.doc(qx=str(self.dd.pk))
        self.assertNotIn("Item B", html)
        self.assertIn("obsolete", html)
        # Réponses exclues : l'avis s'imprime vierge.
        html = self.doc(principal="agrege", verbatims="0", rx=str(self.txt.pk))
        self.assertNotIn("Très bien vu", html)
        self.assertIn("Moyenne", html)

    def test_participants_exclus(self):
        html = self.doc(principal="aucun", individuelles="1", px=str(self.p1.pk))
        self.assertNotIn("P-jeton-un", html)
        self.assertIn("P-jeton-de", html)
        r = self.client.get(reverse("editeur_impression"), {"c": "1", "px": str(self.p1.pk)})
        self.assertContains(r, 'name="p" value="%d" checked' % self.p2.pk, html=False)
        self.assertNotContains(r, 'name="p" value="%d" checked' % self.p1.pk, html=False)

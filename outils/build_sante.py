"""Acteurs de santé : professionnels libéraux (Annuaire Santé, RPPS) et établissements (FINESS).

Deux sources ouvertes de l'Agence du Numérique en Santé, publiées sur data.gouv.fr sous
Licence Ouverte 2.0 et mises à jour chaque mois :

- « Annuaire Santé - Extractions des données en libre accès des professionnels intervenant
  dans le système de santé (RPPS) » : fichier PS_LibreAcces_Personne_activite.
  On ne garde que les professionnels en exercice LIBÉRAL, à l'adresse de leur cabinet
  (adresse professionnelle publiée par l'Annuaire Santé). Aucune donnée personnelle
  autre que le nom d'exercice, la profession et la spécialité ; pas de téléphone ni de
  courriel individuel. Les salariés (hôpital, EHPAD...) ne sont pas listés un par un :
  leur établissement figure dans la couche.
- « FINESS - Structures » : établissements ouverts (hôpitaux, centres et maisons de santé,
  CMP, laboratoires, pharmacies, soins infirmiers à domicile, CLIC, maison médicale de
  garde). Les EHPAD et résidences autonomie ne sont pas repris : ils ont déjà leur couche.

Les cabinets sont placés avec le géocodeur de la Géoplateforme (IGN, data.geopf.fr). Un
point regroupe les professionnels d'une même catégorie à la même adresse. Si l'adresse
n'est pas trouvée, le point est mis au centre de la commune (« position approximative »).

Usage : python3 outils/build_sante.py [--territoire <id>] [--finess <fichier.json.gz>] [--rpps <fichier.zip>]
Sans --finess / --rpps, les fichiers du mois sont téléchargés depuis data.gouv.fr.
Écrit <couches>/securite/sante.geojson.
"""
import csv
import gzip
import io
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import territoires_commun as tc  # noqa: E402

API_DATAGOUV = "https://www.data.gouv.fr/api/1/datasets/"
JEU_FINESS = "69fb10fd3d405934d1077e01"   # FINESS - Structures (ANS)
JEU_RPPS = "6aaace635061abc0468090bb"     # Annuaire Santé, libre accès, format zip (ANS)
GEOCODEUR = "https://data.geopf.fr/geocodage/search"

# --- Professionnels (RPPS) -> catégorie de la légende ------------------------------------
PROFESSIONS = {
    "Chirurgien-Dentiste": "dentiste",
    "Infirmier": "infirmier",
    "Masseur-Kinésithérapeute": "kine",
    "Sage-Femme": "sagefemme",
    "Orthophoniste": "reeducation",
    "Orthoptiste": "reeducation",
    "Pédicure-Podologue": "reeducation",
    "Ergothérapeute": "reeducation",
    "Psychomotricien": "reeducation",
    "Diététicien": "reeducation",
    "Psychologue": "psy",
    "Psychothérapeute": "psy",
    "Ostéopathe": "osteo",
    "Chiropracteur": "osteo",
    # Médecin : généraliste ou spécialiste selon le savoir-faire (voir categorie_medecin).
    # Pharmaciens : la pharmacie vient de FINESS. Opticiens, audioprothésistes : commerces.
}

# --- Établissements (FINESS, catégorie d'établissement) ----------------------------------
ETABLISSEMENTS = {
    "101": "Hôpital", "106": "Hôpital", "355": "Hôpital",
    "362": "Unité de soins de longue durée",
    "124": "Centre de santé", "129": "Établissement de soins",
    "156": "Centre médico-psychologique (CMP)",
    "425": "Accueil thérapeutique à temps partiel (CATTP)",
    "603": "Maison de santé pluriprofessionnelle",
    "611": "Laboratoire d'analyses médicales",
    "617": "Maison médicale de garde",
    "620": "Pharmacie",
    "354": "Soins infirmiers à domicile (SSIAD)",
    "209": "Soins et aide à domicile (SPASAD)",
    "463": "Point d'information seniors (CLIC)",
}

ABREV_VOIE = {"R": "Rue", "AV": "Avenue", "BD": "Boulevard", "PL": "Place", "RTE": "Route", "CHE": "Chemin", "DOM": "Domaine",
              "IMP": "Impasse", "ALL": "Allée", "QUA": "Quai", "SQ": "Square", "LD": "Lieu-dit", "FG": "Faubourg",
              "PRO": "Promenade", "CRS": "Cours", "RES": "Résidence", "HAM": "Hameau", "ZA": "ZA", "ZI": "ZI"}


def normaliser_voie(numero, indice, type_voie, libelle):
    """« 19 », « T », « AV », « DE TOURS » -> « 19 ter Avenue de Tours ». Développe aussi une
    abréviation en tête du libellé (« R GERVAIS CHEVALLIER »)."""
    indice = {"B": "bis", "T": "ter", "Q": "quater"}.get(indice.upper(), indice.lower()) if indice and indice.upper() != "RUE" else ""
    m = re.match(r"^(\d+)\s*(bis|ter|quater|[a-z])?$", numero.strip(), re.I) if numero else None
    if m:
        numero = m.group(1)
        if m.group(2) and not indice:
            indice = {"b": "bis", "t": "ter", "q": "quater"}.get(m.group(2).lower(), m.group(2).lower())
    type_voie = ABREV_VOIE.get(type_voie.upper(), type_voie) if type_voie else ""
    if not type_voie and libelle:
        premier, _, reste = libelle.partition(" ")
        if premier.upper() in ABREV_VOIE and reste:
            type_voie, libelle = ABREV_VOIE[premier.upper()], reste
    texte = " ".join(x for x in [numero, indice, titre(type_voie + " " + libelle)] if x.strip())
    return re.sub(r"\s+", " ", texte).strip()


def lire_json(url):
    with urllib.request.urlopen(url, timeout=120) as r:
        return json.load(r)


def telecharger(jeu, suffixe):
    """Dernière ressource du jeu data.gouv.fr dont l'URL finit par `suffixe`."""
    ressources = lire_json(API_DATAGOUV + jeu + "/")["resources"]
    url = next(r["url"] for r in ressources if r["url"].endswith(suffixe) and "journalier" not in r["url"])
    chemin = os.path.join(tempfile.gettempdir(), os.path.basename(url))
    if not os.path.exists(chemin):
        print("téléchargement", url)
        urllib.request.urlretrieve(url, chemin)
    return chemin


def titre(texte):
    """« MONTVAL SUR LOIR » -> « Montval Sur Loir », puis petits mots en minuscules."""
    t = re.sub(r"(^|[\s'’-])(\w)", lambda m: m.group(1) + m.group(2).upper(), re.sub(r"\s+", " ", str(texte or "")).strip().lower())
    t = re.sub(r" (Du|De|Des|La|Le|Les|Sur|Sous|En|Et|Aux?|D'|L')(?= )", lambda m: m.group(0).lower(), t)
    t = re.sub(r"\b(D|L)'(\w)", lambda m: m.group(1).lower() + "'" + m.group(2).upper(), t)
    return re.sub(r"\b(Msp|Cmp|Cattp|Ssiad|Spasad|Clic|Lbm|Ch|Usld|Sisa|Mmg|Ime)\b", lambda m: m.group(0).upper(), t)


# --- Lambert 93 -> WGS84 (coordonnées FINESS sans latitude/longitude) ----------------------
def lambert93_vers_wgs84(x, y):
    n, c, xs, ys, e = 0.7256077650532670, 11754255.426096, 700000.0, 12655612.049876, 0.08181919106
    lon0 = math.radians(3)
    dx, dy = x - xs, y - ys
    r = math.hypot(dx, dy)
    gamma = math.atan(dx / -dy)
    lon = lon0 + gamma / n
    lat_iso = -1 / n * math.log(abs(r / c))
    lat = 2 * math.atan(math.exp(lat_iso)) - math.pi / 2
    for _ in range(12):
        lat = 2 * math.atan(((1 + e * math.sin(lat)) / (1 - e * math.sin(lat))) ** (e / 2) * math.exp(lat_iso)) - math.pi / 2
    return round(math.degrees(lon), 6), round(math.degrees(lat), 6)


# --- Géocodage ---------------------------------------------------------------------------
_cache = {}


def geocoder(adresse, code_insee, code_postal=None):
    """(lon, lat, approximatif) pour une adresse, limité à la commune (ou au code postal). None si rien."""
    cle = (adresse, code_insee, code_postal)
    if cle in _cache:
        return _cache[cle]
    res = None
    if adresse:
        q = urllib.parse.urlencode({"q": adresse, "citycode": code_insee, "limit": 1} if code_insee
                                   else {"q": adresse, "postcode": code_postal, "limit": 1})
        for essai in range(3):
            try:
                feats = lire_json(GEOCODEUR + "?" + q).get("features", [])
                break
            except Exception:  # noqa: BLE001 - quota ou coupure réseau : on réessaie
                time.sleep(2 * (essai + 1))
                feats = []
        if feats and feats[0]["properties"].get("score", 0) >= 0.5 and feats[0]["properties"].get("type") in ("housenumber", "street", "locality"):
            lon, lat = feats[0]["geometry"]["coordinates"]
            res = (round(lon, 6), round(lat, 6), False)
        time.sleep(0.05)
    _cache[cle] = res
    return res


def centre_commune(code_insee, communes):
    """Centre du bourg (géocodeur, type « municipality »), sinon centre de la boîte de la commune."""
    try:
        q = urllib.parse.urlencode({"q": dict((c, n) for c, n, _ in communes).get(code_insee, code_insee),
                                    "citycode": code_insee, "type": "municipality", "limit": 1})
        feats = lire_json(GEOCODEUR + "?" + q).get("features", [])
        if feats:
            return tuple(round(v, 6) for v in feats[0]["geometry"]["coordinates"])
    except Exception:  # noqa: BLE001
        pass
    for code, _nom, zone in communes:
        if code == code_insee:
            b = zone.boite
            return round((b[0] + b[2]) / 2, 6), round((b[1] + b[3]) / 2, 6)
    return None


# --- Professionnels libéraux ---------------------------------------------------------------
def categorie_medecin(savoir_faire):
    return "generaliste" if not savoir_faire or "Médecine Générale" in savoir_faire else "specialiste"


def professionnels(chemin_zip, codes):
    with zipfile.ZipFile(chemin_zip) as z:
        nom = next(n for n in z.namelist() if "Personne_activite" in n)
        with z.open(nom) as brut:
            lecteur = csv.reader(io.TextIOWrapper(brut, encoding="utf-8"), delimiter="|")
            entete = next(lecteur)
            I = {k: i for i, k in enumerate(entete)}
            col = lambda r, k: r[I[k]].strip() if I[k] < len(r) else ""  # noqa: E731
            vus = set()
            # Une commune fusionnée garde parfois, dans l'Annuaire Santé, le code INSEE de l'ancienne
            # commune (Vouvray-sur-Loir pour Montval-sur-Loir...). On garde donc aussi les lignes du
            # même code postal qu'une commune du territoire : elles sont placées par géocodage puis
            # gardées seulement si le point tombe dans une commune du territoire (voir main).
            departements = {c[:2] for c in codes}
            lignes = [r for r in lecteur if len(r) >= len(entete) - 5 and col(r, "Libellé mode exercice").startswith("Lib")
                      and col(r, "Code commune (coord. structure)")[:2] in departements]
            postaux = {col(r, "Code postal (coord. structure)") for r in lignes if col(r, "Code commune (coord. structure)") in codes}
            for r in lignes:
                code = col(r, "Code commune (coord. structure)")
                ancien = code not in codes
                if ancien and col(r, "Code postal (coord. structure)") not in postaux:
                    continue
                profession = col(r, "Libellé profession")
                sf = col(r, "Libellé savoir-faire")
                if profession == "Médecin":
                    if "Biologie" in sf:
                        continue  # biologiste : le laboratoire est dans FINESS
                    cat = categorie_medecin(sf)
                else:
                    cat = PROFESSIONS.get(profession)
                if not cat:
                    continue
                voie = normaliser_voie(col(r, "Numéro Voie (coord. structure)"), col(r, "Indice répétition voie (coord. structure)"),
                                       col(r, "Libellé type de voie (coord. structure)") or col(r, "Code type de voie (coord. structure)"),
                                       col(r, "Libellé Voie (coord. structure)"))
                cle = (col(r, "Identifiant PP"), voie.upper(), code)
                if cle in vus:
                    continue
                vus.add(cle)
                docteur = col(r, "Libellé civilité d'exercice") == "Docteur" and profession in ("Médecin", "Chirurgien-Dentiste")
                nom_pro = ("Dr " if docteur else "") + titre(col(r, "Prénom d'exercice")) + " " + titre(col(r, "Nom d'exercice"))
                specialite = ""
                if profession == "Médecin" and cat == "specialiste":
                    specialite = sf
                elif profession == "Infirmier" and "pratique avancée" in sf:
                    specialite = "Pratique avancée"
                yield {
                    "categorie": cat, "code": code, "ancien": ancien, "voie": voie,
                    "lieu": col(r, "Complément point géographique (coord. structure)") or col(r, "Complément destinataire (coord. structure)"),
                    "cp": col(r, "Code postal (coord. structure)"), "commune": col(r, "Libellé commune (coord. structure)"),
                    "personne": {"nom": nom_pro.strip(), "profession": "Médecin généraliste" if cat == "generaliste" else profession,
                                 "specialite": specialite,
                                 "telephone": formater_tel(col(r, "Téléphone (coord. structure)"))},
                }


# --- Établissements FINESS -----------------------------------------------------------------
def etablissements(chemin_gz, codes):
    with gzip.open(chemin_gz) as f:
        d = json.load(f)
    for pm in d["pmej"]:
        for e in pm.get("ege") or []:
            g = e["informationsGeneralesEGE"]
            cat = e.get("categorieentiteGeographiqueExercice")
            if g.get("dateFermeture") or e.get("etatObjet") != "A" or cat not in ETABLISSEMENTS:
                continue
            a = (e.get("adresse") or [{}])[0]
            if a.get("cogCommune") not in codes:
                continue
            coord = a.get("coordonneesGeographique") or {}
            if coord.get("directionLongitude") and coord.get("directionLatitude"):
                pos = (round(float(coord["directionLongitude"]), 6), round(float(coord["directionLatitude"]), 6))
            elif coord.get("coordonneeX") and coord.get("coordonneeY"):
                pos = lambert93_vers_wgs84(float(coord["coordonneeX"]), float(coord["coordonneeY"]))
            else:
                pos = None
            voie = a.get("ligneQuatre") or " ".join(x for x in [a.get("numeroVoie"), ABREV_VOIE.get(a.get("typeVoie") or "", a.get("typeVoie")),
                                                                 a.get("libelleVoie")] if x)
            tel = next((c["telecom"].get("telephone") for c in e.get("contact") or [] if (c.get("telecom") or {}).get("telephone")), "")
            yield {
                "nom": g.get("nomEgeLong") or g.get("nomEgeCourt"), "type": ETABLISSEMENTS[cat], "categorie_finess": cat,
                "finess": g.get("numFinessEge"), "code": a["cogCommune"], "voie": titre(voie) if voie and voie.isupper() else (voie or ""),
                "lieu": a.get("complementPointGeographique") or a.get("lieuDit") or "",
                "cp": a.get("codePostal"), "telephone": tel, "pos": pos,
            }


def lieu_propre(lieu):
    """Complément d'adresse utile (« Maison médicale »), sans boîte postale ni CS / Cedex."""
    lieu = titre(lieu) if lieu else ""
    return "" if re.match(r"^(\d|(Bp|Cs|Tsa|Cedex)\b)", lieu, re.I) else lieu


PLURIELS = {"generaliste": ("médecin généraliste", "médecins généralistes"), "specialiste": ("médecin spécialiste", "médecins spécialistes"),
            "dentiste": ("dentiste", "dentistes"), "infirmier": ("infirmier", "infirmiers"), "kine": ("kinésithérapeute", "kinésithérapeutes"),
            "sagefemme": ("sage-femme", "sages-femmes"), "reeducation": ("professionnel de rééducation", "professionnels de rééducation"),
            "psy": ("psychologue", "psychologues"), "osteo": ("ostéopathe", "ostéopathes")}


ORDRE_CATEGORIES = ["etablissement", "generaliste", "specialiste", "dentiste", "infirmier", "kine", "sagefemme",
                    "reeducation", "psy", "osteo", "pharmacie"]


METIERS_PLURIEL = {"Orthophoniste": "orthophonistes", "Orthoptiste": "orthoptistes", "Pédicure-Podologue": "pédicures-podologues",
                   "Ergothérapeute": "ergothérapeutes", "Psychomotricien": "psychomotriciens", "Diététicien": "diététiciens",
                   "Psychologue": "psychologues", "Psychothérapeute": "psychothérapeutes", "Ophtalmologie": "ophtalmologues"}


def titre_cabinet(categorie, personnes, lieu):
    if len(personnes) == 1:
        return personnes[0]["nom"]
    metiers = {x.get("specialite") or x["profession"] for x in personnes}
    pluriel = METIERS_PLURIEL.get(metiers.pop()) if len(metiers) == 1 else None
    n = f"{len(personnes)} {pluriel or PLURIELS[categorie][1]}"
    nomme = re.search(r"maison|cabinet|msp|centre|p[ôo]le|sant[ée]|m[ée]dic|ophta", lieu or "", re.I)
    return f"{lieu} · {n}" if nomme else n[0].upper() + n[1:]


FICHIER_DOCTOLIB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sante_doctolib.tsv")


def cle_nom(commune, nom):
    import unicodedata
    t = unicodedata.normalize("NFD", f"{commune}|{nom}").encode("ascii", "ignore").decode().lower()
    t = re.sub(r"\bdr\.? ", "", t)
    return re.sub(r"[^a-z|]+", " ", t).strip()


FICHIER_EXCLUS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sante_exclus.tsv")


def lire_exclus():
    """Professionnels à ne pas afficher (cessation d'activité signalée, encore dans l'Annuaire Santé)."""
    exclus = set()
    if os.path.exists(FICHIER_EXCLUS):
        with open(FICHIER_EXCLUS, encoding="utf-8") as f:
            for ligne in f:
                morceaux = ligne.rstrip("\n").split("\t")
                if not ligne.startswith("#") and len(morceaux) >= 2 and morceaux[1].strip():
                    exclus.add(cle_nom(morceaux[0], morceaux[1]))
    return exclus


FICHIER_CORRECTIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sante_corrections.tsv")


def lire_corrections():
    """{clé commune|nom: (adresse, commune)} : adresse de cabinet confirmée à la main."""
    corrections = {}
    if os.path.exists(FICHIER_CORRECTIONS):
        with open(FICHIER_CORRECTIONS, encoding="utf-8") as f:
            for ligne in f:
                m = ligne.rstrip("\n").split("\t")
                if not ligne.startswith("#") and len(m) >= 4 and m[2].strip():
                    corrections[cle_nom(m[0], m[1])] = (m[2].strip(), m[3].strip())
    return corrections


def lire_doctolib():
    """{clé commune|nom: adresse de la page Doctolib}, saisi à la main (voir le fichier)."""
    liens = {}
    if os.path.exists(FICHIER_DOCTOLIB):
        with open(FICHIER_DOCTOLIB, encoding="utf-8") as f:
            for ligne in f:
                morceaux = ligne.rstrip("\n").split("\t")
                if ligne.startswith("#") or len(morceaux) < 3 or not morceaux[2].startswith("https://www.doctolib.fr/"):
                    continue
                liens[cle_nom(morceaux[0], morceaux[1])] = morceaux[2].strip()
    return liens


def formater_tel(t):
    t = re.sub(r"\D", "", t or "")
    return " ".join(t[i:i + 2] for i in range(0, 10, 2)) if len(t) == 10 else t


def main():
    ident, args = tc.separer_argument(sys.argv)
    chemin_finess = args[args.index("--finess") + 1] if "--finess" in args else telecharger(JEU_FINESS, ".json.gz")
    chemin_rpps = args[args.index("--rpps") + 1] if "--rpps" in args else telecharger(JEU_RPPS, ".zip")
    territoire = tc.charger(ident)
    _zone, communes = tc.charger_zones(territoire)
    codes = set(territoire.communes)
    nom_commune = territoire.communes

    features = []
    doctolib = lire_doctolib()
    exclus = lire_exclus()
    corrections = lire_corrections()
    code_de_nom = {cle_nom(nom, ""): code for code, nom in nom_commune.items()}

    # Cabinets : chaque adresse est géocodée, puis un point par (position, catégorie) : deux
    # graphies d'une même adresse (« 19TER Avenue TOURS », « 19t Av de Tours ») se rejoignent.
    cabinets = {}
    for p in professionnels(chemin_rpps, codes):
        if p["ancien"]:
            g = geocoder(f"{p['voie']} {p['cp']} {p['commune']}", None, p["cp"]) if p["voie"] else None
            code = tc.commune_de(g[0], g[1], communes)[0] if g else None
            if not code:
                continue
            p["code"] = code
        commune = nom_commune[p["code"]]
        if cle_nom(commune, p["personne"]["nom"]) in exclus:
            continue
        corr = corrections.get(cle_nom(commune, p["personne"]["nom"]))
        if corr and cle_nom(corr[1], "") in code_de_nom:
            p["voie"], p["code"], p["lieu"] = corr[0], code_de_nom[cle_nom(corr[1], "")], ""
            commune = nom_commune[p["code"]]
        g = geocoder(f"{p['voie']} {p['cp']} {commune}", p["code"]) if p["voie"] else None
        pos, approx = (g[:2], False) if g else (centre_commune(p["code"], communes), True)
        cle = (round(pos[0], 4), round(pos[1], 4), p["categorie"])
        c = cabinets.setdefault(cle, {"categorie": p["categorie"], "code": p["code"], "voie": p["voie"], "lieu": p["lieu"],
                                      "cp": p["cp"], "pos": pos, "approx": approx, "personnes": []})
        if not c["lieu"] and p["lieu"]:
            c["lieu"] = p["lieu"]
        deja = next((x for x in c["personnes"] if x["nom"] == p["personne"]["nom"]), None)
        if not deja:
            c["personnes"].append(p["personne"])
        elif not deja["telephone"] and p["personne"]["telephone"]:
            deja["telephone"] = p["personne"]["telephone"]
    for c in cabinets.values():
        c["personnes"].sort(key=lambda x: (x["profession"], x["nom"].replace("Dr ", "").split(" ")[-1]))
        for x in c["personnes"]:
            lien = doctolib.get(cle_nom(nom_commune[c["code"]], x["nom"]))
            if lien:
                x["doctolib"] = lien
        # Téléphone du cabinet publié par l'Annuaire Santé : un seul numéro pour tous -> numéro du
        # cabinet ; sinon chacun garde le sien. Pas de numéro inventé pour ceux qui n'en ont pas.
        numeros = {x["telephone"] for x in c["personnes"] if x["telephone"]}
        tel_cabinet = numeros.pop() if len(numeros) == 1 and all(x["telephone"] for x in c["personnes"]) else ""
        for x in c["personnes"]:
            if tel_cabinet or not x["telephone"]:
                x.pop("telephone")
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": list(c["pos"])}, "properties": {
            "categorie": c["categorie"], "source": "rpps", "telephone": tel_cabinet, "titre": titre_cabinet(c["categorie"], c["personnes"], lieu_propre(c["lieu"])),
            "personnes": c["personnes"], "lieu": lieu_propre(c["lieu"]), "adresse": "" if c["approx"] and re.search(r"\bBp\b|Cedex|Courrier", c["voie"]) else c["voie"],
            "cp": c["cp"], "commune": nom_commune[c["code"]], "insee": c["code"], "approximatif": c["approx"]}})

    # Établissements.
    for e in etablissements(chemin_finess, codes):
        commune = nom_commune[e["code"]]
        pos, approx = e["pos"], False
        if not pos:
            g = geocoder(f"{e['voie']} {e['cp']} {commune}", e["code"]) if e["voie"] else None
            pos = g[:2] if g else centre_commune(e["code"], communes)
            approx = not g
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": list(pos)}, "properties": {
            "categorie": "pharmacie" if e["categorie_finess"] == "620" else "etablissement", "source": "finess",
            "titre": titre(e["nom"]), "type": e["type"], "finess": e["finess"], "telephone": formater_tel(e["telephone"]),
            "lieu": lieu_propre(e["lieu"]), "adresse": e["voie"], "cp": e["cp"], "commune": commune,
            "insee": e["code"], "approximatif": approx}})
        lien = doctolib.get(cle_nom(commune, titre(e["nom"])))
        if lien:
            features[-1]["properties"]["doctolib"] = lien

    # Plusieurs points à la même position (maison de santé : médecins, infirmiers, kinés...) :
    # on les écarte en petit cercle (~12 m) pour qu'on puisse cliquer sur chacun.
    par_position = {}
    for ft in features:
        par_position.setdefault(tuple(round(v, 5) for v in ft["geometry"]["coordinates"]), []).append(ft)
    for groupe in par_position.values():
        if len(groupe) < 2:
            continue
        groupe.sort(key=lambda ft: [t for t in ORDRE_CATEGORIES].index(ft["properties"]["categorie"]))
        lon0, lat0 = groupe[0]["geometry"]["coordinates"]
        for i, ft in enumerate(groupe):
            angle = 2 * math.pi * i / len(groupe)
            ft["geometry"]["coordinates"] = [round(lon0 + 0.00016 * math.sin(angle), 6), round(lat0 + 0.00011 * math.cos(angle), 6)]

    if not features:
        sys.exit("Aucun acteur de santé trouvé : le fichier existant est gardé.")
    features.sort(key=lambda f: (f["properties"]["commune"], f["properties"]["categorie"], f["properties"]["titre"]))
    chemin = os.path.join(territoire.couches, "securite", "sante.geojson")
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    with open(chemin, "w", encoding="utf-8") as f:
        json.dump({"type": "FeatureCollection",
                   "source": "Agence du Numérique en Santé : Annuaire Santé (RPPS, libre accès) et FINESS, data.gouv.fr, Licence Ouverte 2.0",
                   "features": features},
                  f, ensure_ascii=False, separators=(",", ":"))
    compte = {}
    for ft in features:
        p = ft["properties"]
        compte[p["categorie"]] = compte.get(p["categorie"], 0) + len(p.get("personnes") or [1])
    approx = sum(1 for ft in features if ft["properties"]["approximatif"])
    n_doc = sum(1 for ft in features for x in (ft["properties"].get("personnes") or [ft["properties"]]) if x.get("doctolib"))
    print(f"{ident} : {len(features)} points ({approx} approximatifs) ; {compte} ; {n_doc} liens Doctolib")


if __name__ == "__main__":
    main()

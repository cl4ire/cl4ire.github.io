"""Accidents de la route : couches/mobilite/accidents.geojson.

Source : bases annuelles des accidents corporels de la circulation routière (fichier BAAC),
Observatoire national interministériel de la sécurité routière / ministère de l'Intérieur,
data.gouv.fr, Licence Ouverte. Un accident corporel = au moins une victime (blessé ou tué)
constaté par la gendarmerie ou la police.

On garde les 5 dernières années publiées et, pour ne pas désigner les victimes, seulement le
mois et l'année, le moment de la journée (jour / nuit), le type de route, la gravité et les
véhicules en cause : ni âge, ni sexe, ni heure précise.

Usage : python3 outils/build_accidents.py [--territoire geobelinois]
"""
import csv
import io
import json
import os
import re
import sys
import time
import urllib.request
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import territoires_commun as tc  # noqa: E402

JEU = "https://www.data.gouv.fr/api/1/datasets/53698f4ca3a729239d2036df/"
CACHE = "/tmp/baac-cache"
NB_ANNEES = 5

LUM = {"1": "jour", "2": "aube ou crépuscule", "3": "nuit", "4": "nuit", "5": "nuit"}
CATR = {"1": "Autoroute", "2": "Route nationale", "3": "Route départementale", "4": "Voie communale",
        "5": "Hors réseau public", "6": "Parking", "7": "Route de métropole", "9": "Autre voie"}
# Catégories de véhicules regroupées (nomenclature BAAC « catv »).
CATV = {}
for codes, nom in ((("07", "10"), "voiture ou utilitaire"), (("01", "80"), "vélo"), (("50", "60"), "trottinette ou engin"),
                   (("02", "30", "41"), "cyclomoteur"), (("31", "32", "33", "34", "42", "43"), "moto"),
                   (("13", "14", "15", "16", "17"), "poids lourd"), (("20", "21"), "tracteur ou engin agricole"),
                   (("37", "38", "39", "40"), "bus ou car")):
    for c in codes:
        CATV[c] = nom


def telecharger(url, chemin):
    if os.path.exists(chemin) and os.path.getsize(chemin) > 0:
        return chemin
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    for essai in range(5):
        try:
            with urllib.request.urlopen(url, timeout=300) as r, open(chemin + ".part", "wb") as f:
                f.write(r.read())
            os.replace(chemin + ".part", chemin)
            return chemin
        except Exception as e:
            print(f"  {os.path.basename(chemin)} essai {essai + 1} : {e}", flush=True)
            time.sleep(5 * (essai + 1))
    raise RuntimeError(f"Téléchargement impossible : {url}")


def ressources():
    """{année: {"caract": url, "lieux": url, "usagers": url, "vehicules": url}} depuis la fiche data.gouv."""
    for essai in range(5):
        try:
            with urllib.request.urlopen(JEU, timeout=120) as r:
                jeu = json.load(r)
            break
        except Exception as e:
            print(f"  data.gouv essai {essai + 1} : {e}", flush=True)
            time.sleep(5 * (essai + 1))
    else:
        raise RuntimeError("data.gouv.fr injoignable")
    par_annee = defaultdict(dict)
    for res in jeu["resources"]:
        titre = res["title"].lower()
        m = re.search(r"(20\d\d)", titre)
        if not m or "immatricul" in titre:
            continue
        for type_ in ("caract", "carcteristiques", "lieux", "usagers", "vehicules"):
            if titre.startswith(type_):
                cle = "caract" if type_.startswith("carc") else type_
                par_annee[int(m.group(1))].setdefault(cle, res["url"])
    completes = {a: v for a, v in par_annee.items() if len(v) == 4}
    return {a: completes[a] for a in sorted(completes)[-NB_ANNEES:]}


def lire(chemin):
    with open(chemin, "rb") as f:
        brut = f.read()
    try:
        texte = brut.decode("utf-8-sig")
    except UnicodeDecodeError:
        texte = brut.decode("latin-1")
    sep = ";" if texte.count(";", 0, 500) > texte.count(",", 0, 500) else ","
    for r in csv.DictReader(io.StringIO(texte), delimiter=sep):
        yield {k.strip().strip('"').lower(): (v or "").strip().strip('"').strip() for k, v in r.items() if k}


def main():
    ident, _ = tc.separer_argument(sys.argv)
    T = tc.charger(ident)
    epci, _ = tc.charger_zones(T)
    accidents = {}
    annees = ressources()
    for annee, urls in annees.items():
        fichiers = {k: telecharger(u, os.path.join(CACHE, f"{k}-{annee}.csv")) for k, u in urls.items()}
        for r in lire(fichiers["caract"]):
            if r.get("com") not in T.communes:
                continue
            try:
                lat, lon = float(r["lat"].replace(",", ".")), float(r["long"].replace(",", "."))
            except (KeyError, ValueError):
                continue
            if not epci.contient(lon, lat):
                continue
            num = r.get("num_acc") or r.get("accident_id")
            accidents[num] = {"coord": [round(lon, 5), round(lat, 5)], "annee": annee, "mois": int(r["mois"]),
                              "commune": T.communes[r["com"]], "moment": LUM.get(r.get("lum"), ""),
                              "agglo": r.get("agg") == "2", "tues": 0, "hospitalises": 0, "blesses": 0,
                              "vehicules": [], "route": "", "voie": ""}
        for r in lire(fichiers["lieux"]):
            a = accidents.get(r.get("num_acc") or r.get("accident_id"))
            if a and not a["route"]:
                a["route"] = CATR.get(r.get("catr"), "")
                voie = r.get("voie", "")
                prefixe = {"1": "A", "2": "N", "3": "D"}.get(r.get("catr"))
                if prefixe and re.fullmatch(r"\d+[A-Z]?", voie or ""):
                    a["voie"] = prefixe + voie.lstrip("0")
        for r in lire(fichiers["usagers"]):
            a = accidents.get(r.get("num_acc") or r.get("accident_id"))
            if a:
                g = r.get("grav")
                if g == "2":
                    a["tues"] += 1
                elif g == "3":
                    a["hospitalises"] += 1
                elif g == "4":
                    a["blesses"] += 1
        for r in lire(fichiers["vehicules"]):
            a = accidents.get(r.get("num_acc") or r.get("accident_id"))
            if a:
                a["vehicules"].append(CATV.get(r.get("catv", "").zfill(2), "autre véhicule"))
        print(f"  {annee} : {sum(1 for a in accidents.values() if a['annee'] == annee)} accident(s)", flush=True)

    features = []
    for a in accidents.values():
        grav = "mortel" if a["tues"] else ("grave" if a["hospitalises"] else "leger")
        props = {k: a[k] for k in ("annee", "mois", "commune", "moment", "route", "tues", "hospitalises", "blesses")}
        props["gravite"] = grav
        if a["voie"]:
            props["voie"] = a["voie"]
        props["agglo"] = a["agglo"]
        props["vehicules"] = sorted(set(a["vehicules"]))
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": a["coord"]}, "properties": props})
    if not features:
        sys.exit("Aucun accident trouvé : fichier existant gardé")
    features.sort(key=lambda f: (-f["properties"]["annee"], -f["properties"]["mois"], f["properties"]["commune"]))
    chemin = os.path.join(T.couches, "mobilite", "accidents.geojson")
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    meta = {"type": "FeatureCollection", "annees": [min(annees), max(annees)]}
    entete = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))[:-1]
    with open(chemin, "w", encoding="utf-8") as fh:
        fh.write(entete + ',"features":[\n' + ",\n".join(json.dumps(f, ensure_ascii=False, separators=(",", ":")) for f in features) + "\n]}\n")
    print(f"{chemin} : {len(features)} accidents ({min(annees)}-{max(annees)}), {os.path.getsize(chemin) // 1024} Ko")


if __name__ == "__main__":
    main()

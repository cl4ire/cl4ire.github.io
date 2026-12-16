"""Électricité produite dans chaque commune : panneaux solaires, éoliennes, méthaniseurs, moulins...

Source : « Registre national des installations de production et de stockage d'électricité »
(ODRÉ, Open Data Réseaux Énergies : RTE, Enedis et les autres gestionnaires de réseau),
mis à jour chaque trimestre, Licence Ouverte. Une ligne par installation de 36 kW ou plus
(son nom est souvent « Confidentiel »), plus une ligne par commune et par filière qui
regroupe toutes les petites installations (les panneaux sur les toits des maisons).

Écrit <couches>/urbanisme/electricite.geojson : le contour de chaque commune du territoire
(couches/communes.geojson), avec la puissance installée et l'électricité envoyée sur le
réseau en un an, par filière, et la liste des grosses installations.

Usage : python3 outils/build_electricite.py [--territoire <id>]
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import territoires_commun as tc  # noqa: E402

API = ("https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets/"
       "registre-national-installation-production-stockage-electricite-agrege/exports/json")
CACHE = "/tmp/odre-registre-72.json"

# Filières du registre -> libellé court, ordre d'affichage.
FILIERES = {
    "Solaire": "Solaire",
    "Eolien": "Éolien",
    "Bioénergies": "Méthanisation et biomasse",
    "Hydraulique": "Hydraulique (moulins, barrages)",
    "Thermique non renouvelable": "Thermique (gaz, fioul)",
    "Autre": "Autre",
}
STOCKAGE = "Stockage non hydraulique"
SEUIL_LISTE_KW = 250  # installations listées une par une dans la fiche


def telecharger(departements):
    if os.path.exists(CACHE) and time.time() - os.path.getmtime(CACHE) < 6 * 3600:
        with open(CACHE, encoding="utf-8") as f:
            return json.load(f)
    filtre = " or ".join(f'codedepartement="{d}"' for d in sorted(departements))
    url = API + "?" + urllib.parse.urlencode({"where": filtre})
    for essai in range(4):
        try:
            with urllib.request.urlopen(url, timeout=300) as r:
                donnees = json.load(r)
            break
        except OSError:
            if essai == 3:
                raise
            time.sleep(10 * (essai + 1))
    with open(CACHE, "w", encoding="utf-8") as f:
        json.dump(donnees, f)
    return donnees


def nombre(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def main():
    ident, _ = tc.separer_argument(sys.argv)
    territoire = tc.charger(ident)
    with open(os.path.join(territoire.couches, "communes.geojson"), encoding="utf-8") as f:
        communes = json.load(f)["features"]
    codes = {c["properties"]["code_insee"] for c in communes}
    registre = telecharger({code[:2] for code in codes})
    if not registre:
        sys.exit("electricite : registre vide, fichier existant gardé")

    par_commune = {code: [] for code in codes}
    for ligne in registre:
        code = ligne.get("codeinseecommune") or ligne.get("codeinseecommuneimplantation")
        if code in par_commune and ligne.get("datederaccordement") is None:
            par_commune[code].append(ligne)

    features = []
    for commune in communes:
        p = commune["properties"]
        lignes = par_commune[p["code_insee"]]
        filieres, liste, batteries = {}, [], 0
        for l in lignes:
            if l.get("filiere") == STOCKAGE:
                batteries += int(l.get("nbinstallations") or 1)
                continue
            nom = FILIERES.get(l.get("filiere"), "Autre")
            f = filieres.setdefault(nom, {"filiere": nom, "installations": 0, "kw": 0.0, "mwh": 0.0})
            f["installations"] += int(l.get("nbinstallations") or 1)
            f["kw"] += nombre(l.get("puismaxinstallee"))
            f["mwh"] += nombre(l.get("energieannuelleglissanteinjectee")) / 1000
            if (l.get("nbinstallations") or 1) == 1 and nombre(l.get("puismaxinstallee")) >= SEUIL_LISTE_KW:
                nom_inst = (l.get("nominstallation") or "").strip()
                liste.append({
                    "nom": None if nom_inst.lower() in ("", "confidentiel") else nom_inst,
                    "filiere": nom,
                    "technologie": l.get("technologie"),
                    "kw": round(nombre(l.get("puismaxinstallee"))),
                    "mwh": round(nombre(l.get("energieannuelleglissanteinjectee")) / 1000),
                    "depuis": (l.get("datemiseenservice_date") or "")[:4] or None,
                })
        ordre = list(FILIERES.values())
        filieres = sorted(filieres.values(), key=lambda f: ordre.index(f["filiere"]))
        for f in filieres:
            f["kw"], f["mwh"] = round(f["kw"]), round(f["mwh"])
        liste.sort(key=lambda x: -x["kw"])
        mwh = sum(f["mwh"] for f in filieres)
        features.append({"type": "Feature", "geometry": commune["geometry"], "properties": {
            "commune": p.get("nom_offici"),
            "code_insee": p["code_insee"],
            "population": p.get("population"),
            "installations": sum(f["installations"] for f in filieres),
            "kw": sum(f["kw"] for f in filieres),
            "mwh": mwh,
            "kwh_par_habitant": round(mwh * 1000 / p["population"]) if p.get("population") else None,
            "filieres": filieres,
            "grosses": liste[:12],
            "grosses_en_plus": max(0, len(liste) - 12),
            "batteries": batteries,
        }})

    sortie = os.path.join(territoire.couches, "urbanisme", "electricite.geojson")
    os.makedirs(os.path.dirname(sortie), exist_ok=True)
    with open(sortie, "w", encoding="utf-8") as f:
        json.dump({"type": "FeatureCollection",
                   "source": "ODRÉ - registre national des installations de production et de stockage d'électricité",
                   "features": features}, f, ensure_ascii=False, separators=(",", ":"))
    total = sum(x["properties"]["mwh"] for x in features)
    print(f"electricite : {len(features)} communes, {total:,.0f} MWh par an -> {sortie}")


if __name__ == "__main__":
    main()

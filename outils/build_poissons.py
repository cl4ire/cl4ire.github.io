"""Poissons des rivières : couches/nature/poissons.geojson.

Source : inventaires piscicoles de l'OFB (base ASPE), API Hub'eau « État piscicole »
(hubeau.eaufrance.fr, Licence Ouverte 2.0). Les agents de l'OFB et les fédérations de pêche
pêchent à l'électricité un tronçon de rivière, comptent et mesurent chaque poisson puis le
remettent à l'eau. Un point = un lieu de pêche d'inventaire ; la fiche donne les espèces de la
dernière pêche (nombre de poissons de chaque espèce) et l'indice poissons rivière (IPR).

Usage : python3 outils/build_poissons.py [--territoire geobelinois]
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import territoires_commun as tc  # noqa: E402

API = "https://hubeau.eaufrance.fr/api/v1/etat_piscicole"
DEPUIS = "2010-01-01"
CHAMPS_OBS = ("code_operation,date_operation,code_point_prelevement_aspe,code_lot,effectif_lot,"
              "nom_commun_taxon,nom_latin_taxon,code_alternatif_taxon,code_commune,libelle_commune,"
              "localisation_precise_point_prelevement,libelle_station,longitude,latitude")


def appeler(chemin, params):
    url = f"{API}/{chemin}?" + urllib.parse.urlencode(params)
    for essai in range(4):
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                return json.load(r)
        except Exception as e:
            print(f"  Hub'eau essai {essai + 1} : {e}", flush=True)
            time.sleep(5 * (essai + 1))
    raise RuntimeError("Hub'eau injoignable")


def tout(chemin, params):
    """Toutes les pages (l'API plafonne à 20 000 résultats : on interroge commune par commune)."""
    lignes, page = [], 1
    while True:
        d = appeler(chemin, {**params, "size": 5000, "page": page})
        lignes += d.get("data", [])
        if not d.get("next"):
            return lignes
        page += 1


def nom_propre(nom):
    """« Goujon indéterminé (Gobio) » -> « Goujon » ; « Truite de riviere » -> « Truite de rivière »."""
    nom = (nom or "").split(" indéterminé")[0].split(" indéterminée")[0].strip()
    return nom.replace("riviere", "rivière")


def main():
    ident, _ = tc.separer_argument(sys.argv)
    T = tc.charger(ident)
    epci, communes = tc.charger_zones(T)
    points = {}
    for code in T.communes:
        for o in tout("observations", {"code_commune": code, "date_operation_min": DEPUIS, "fields": CHAMPS_OBS}):
            if o.get("longitude") is None or not epci.contient(o["longitude"], o["latitude"]):
                continue
            pt = points.setdefault(o["code_point_prelevement_aspe"], {
                "coord": [round(o["longitude"], 5), round(o["latitude"], 5)],
                "commune": T.communes.get(o.get("code_commune")) or tc_titre(o.get("libelle_commune")),
                "lieu": o.get("localisation_precise_point_prelevement") or o.get("libelle_station") or "",
                "operations": defaultdict(dict)})
            # Une ligne par poisson mesuré : on compte chaque lot une seule fois.
            pt["operations"][(o["date_operation"][:10], o["code_operation"])][o["code_lot"]] = (
                nom_propre(o["nom_commun_taxon"]), o.get("nom_latin_taxon") or "", o.get("effectif_lot") or 0)
        print(f"  {T.communes[code]} : {len(points)} lieu(x) de pêche au total", flush=True)

    # Indice poissons rivière (IPR) de chaque pêche, quand il est calculé.
    ipr = {}
    for code in T.communes:
        for i in tout("indicateurs", {"code_commune": code, "date_operation_min": DEPUIS,
                                      "fields": "code_operation,ipr_libelle_classe,ipr_note"}):
            if i.get("ipr_libelle_classe"):
                ipr[i["code_operation"]] = i["ipr_libelle_classe"]

    features = []
    for code_pt, pt in points.items():
        ops = sorted(pt["operations"].items())
        (date, code_op), lots = ops[-1]
        especes = defaultdict(lambda: [0, ""])
        for nom, latin, n in lots.values():
            especes[nom][0] += n
            especes[nom][1] = especes[nom][1] or latin
        liste = sorted(([nom, n, latin] for nom, (n, latin) in especes.items()), key=lambda e: (-e[1], e[0]))
        # IPR de la pêche la plus récente qui en a un.
        etat = next(((d, ipr[c]) for (d, c), _ in reversed(ops) if c in ipr), None)
        props = {
            "nom": nom_lieu(pt["lieu"]) or f"Pêche d'inventaire à {pt['commune']}",
            "commune": pt["commune"],
            "date": date,
            "nbPeches": len(ops),
            "premiere": ops[0][0][0][:4],
            "especes": liste,
            "nbEspeces": len(liste),
            "nbPoissons": sum(e[1] for e in liste),
        }
        if etat:
            props["ipr"], props["iprDate"] = etat[1], etat[0]
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": pt["coord"]}, "properties": props})
    if not features:
        sys.exit("Aucune pêche d'inventaire trouvée : fichier existant gardé")
    features.sort(key=lambda f: (f["properties"]["commune"], f["properties"]["nom"]))
    chemin = os.path.join(T.couches, "nature", "poissons.geojson")
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    with open(chemin, "w", encoding="utf-8") as fh:
        fh.write('{"type":"FeatureCollection","source":"OFB, inventaires piscicoles (Hub\'eau)","features":[\n'
                 + ",\n".join(json.dumps(f, ensure_ascii=False, separators=(",", ":")) for f in features) + "\n]}\n")
    print(f"{chemin} : {len(features)} lieux de pêche, {os.path.getsize(chemin) // 1024} Ko")


def nom_lieu(lieu):
    """« LOIR à NOGENT-SUR-LOIR » -> « Loir à Nogent-sur-Loir » ; « RAU DE X » -> « Ruisseau de X »."""
    lieu = (lieu or "").strip()
    if not lieu:
        return ""
    for sep in (" à ", " À ", " A "):
        if sep in lieu:
            riv, lieu_dit = lieu.split(sep, 1)
            riv = tc_titre(riv)
            riv = "Ruisseau" + riv[3:] if riv.startswith("Rau") else riv
            return f"{riv} à {tc_titre(lieu_dit)}"
    return tc_titre(lieu) if lieu.isupper() else lieu


def tc_titre(nom):
    """« SAINT-PIERRE-DU-LOROUER » -> « Saint-Pierre-du-Lorouer » (accents absents de la source)."""
    petits = {"de", "du", "des", "la", "le", "les", "sur", "en", "sous", "l", "d", "et"}
    morceaux = (nom or "").lower().replace("'", "' ").split("-")
    sortie = []
    for i, m in enumerate(morceaux):
        mots = [w if (w in petits and (i or j)) else w.capitalize() for j, w in enumerate(m.split(" "))]
        sortie.append(" ".join(mots))
    return "-".join(sortie).replace("' ", "'")


if __name__ == "__main__":
    main()

"""Bruit des routes et des voies ferrées : classement sonore des infrastructures de la Sarthe.

Sources (DDT de la Sarthe, data.gouv.fr, flux WFS du serveur geo-ide du ministère) :
- routes : « Révision du classement sonore routier en 2025 » (arrêté de 2025) ;
- voies ferrées : « Révision du classement sonore en 2020 », seulement les voies ferrées
  (lignes SNCF, LGV), les routes de 2020 étant remplacées par la révision de 2025.

Chaque tronçon a une catégorie (1 = la plus bruyante, 5 = la moins bruyante) et la
largeur du « secteur affecté par le bruit » de chaque côté de la voie : un logement neuf
construit dans ce secteur doit être isolé contre le bruit.

Le serveur ne sait renvoyer que du GML en Lambert 93. Le script trace, en Lambert 93
(mètres), la bande de part et d'autre de la voie (shapely), puis la convertit en GeoJSON
WGS84 avec les fonctions de build_ppr.py. On garde les tronçons qui passent dans une
commune du territoire. La largeur se compte en principe depuis le bord de la chaussée :
on la compte depuis l'axe de la voie plus la demi-chaussée quand elle est connue.

Usage : python3 outils/build_bruit.py [--territoire <id>]
Écrit <couches>/risques/bruit.geojson.
"""
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET

from shapely.geometry import MultiLineString

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import territoires_commun as tc  # noqa: E402
from build_ppr import NS, depuis_l93, simplifier, vers_l93  # noqa: E402

BASE = "https://ogc.geo-ide.developpement-durable.gouv.fr/wxs?map=/opt/data/stack/mapfiles/1.4/org_38086/"
ROUTES = (BASE + "8254e1d7-47a3-4ea8-952d-ba64763729ae.internet.map", "ms:L_CLASSEMENT_SONORE_ROUTES_2025_L_072")
REVISION_2020 = (BASE + "2ec063fd-de59-425e-ad23-6f9963992904.internet.map", "ms:L_CLASSEMENT_SONORE_REVISION_2020_L_072")
TOLERANCE_M = 3.0

# Largeur réglementaire du secteur affecté par le bruit, de chaque côté de la voie
# (arrêté du 30 mai 1996), au cas où le champ manque.
LARGEURS = {"1": 300, "2": 250, "3": 100, "4": 30, "5": 10}


def telecharger(service, boite_l93):
    wfs, couche = service
    url = (f"{wfs}&SERVICE=WFS&VERSION=1.0.0&REQUEST=GetFeature&TYPENAME={couche}"
           f"&BBOX={','.join(str(round(v)) for v in boite_l93)}")
    with urllib.request.urlopen(url, timeout=300) as r:
        return ET.fromstring(r.read())


def champ(elem, *noms):
    for nom in noms:
        e = elem.find("ms:" + nom, NS)
        if e is not None and e.text and e.text.strip():
            return e.text.strip()
    return ""


def lignes_l93(elem):
    res = []
    for ls in elem.iter("{%s}LineString" % NS["gml"]):
        txt = ls.find("gml:coordinates", NS).text.split()
        pts = [tuple(map(float, c.split(",")[:2])) for c in txt]
        if len(pts) >= 2:
            res.append(pts)
    return res


def bande_wgs84(lignes, largeur):
    """Bande de `largeur` mètres de chaque côté des lignes (Lambert 93) -> géométrie GeoJSON WGS84."""
    geom = MultiLineString(lignes).buffer(largeur, quad_segs=4).simplify(TOLERANCE_M)
    polys = [geom] if geom.geom_type == "Polygon" else list(geom.geoms)
    coords = []
    for poly in polys:
        anneaux = [poly.exterior] + list(poly.interiors)
        coords.append([[list(depuis_l93(x, y)) for x, y in a.coords] for a in anneaux])
    return {"type": "Polygon", "coordinates": coords[0]} if len(coords) == 1 else {"type": "MultiPolygon", "coordinates": coords}


def est_voie_ferree(nom):
    # Dans la révision 2020, les voies ferrées portent un numéro de ligne SNCF
    # (« 3099,3913-A ») ou un nom de LGV / raccordement.
    return bool(re.match(r"^\d{4}", nom)) or nom.lower().startswith(("ligne lgv", "raccordement"))


def nom_lisible(nom, ferre):
    if ferre:
        if re.match(r"^\d{4}", nom):
            return "Voie ferrée (ligne SNCF " + nom.replace(",", ", ") + ")"
        return re.sub(r"\s+", " ", nom.replace("Connerrre", "Connerré").replace("Connerre", "Connerré"))
    nom = re.sub(r"\s*\(\d+\)$", "", nom).strip()   # « RD 311.3 (1) » -> « RD 311.3 »
    m = re.search(r"\b(A\d+)", nom)
    if nom.upper().startswith("AUTOROUTE") and m:
        return "Autoroute " + m.group(1)                # « AUTOROUTE SUD A28.3 » -> « Autoroute A28 »
    m = re.match(r"^R?(D|N)\s*(\d+)", nom)
    if m:
        return f"R{m.group(1)} {m.group(2)}"           # « RD 338 SUD 4 », « D338 » -> « RD 338 »
    return nom.capitalize() if nom.isupper() else nom


def main():
    ident, _ = tc.separer_argument(sys.argv)
    territoire = tc.charger(ident)
    zone, communes = tc.charger_zones(territoire)
    x0, y0, x1, y1 = zone.boite
    coins = [vers_l93(x, y) for x, y in ((x0, y0), (x1, y0), (x0, y1), (x1, y1))]
    boite = (min(c[0] for c in coins), min(c[1] for c in coins), max(c[0] for c in coins), max(c[1] for c in coins))

    features = []
    for service, annee in ((ROUTES, 2025), (REVISION_2020, 2020)):
        racine = telecharger(service, boite)
        for membre in racine.iter("{%s}featureMember" % NS["gml"]):
            elem = membre[0]
            nom_brut = champ(elem, "NOMTRONCON", "NOM_TRONCO")
            ferre = est_voie_ferree(nom_brut)
            if annee == 2020 and not ferre:
                continue  # routes : on garde la révision 2025
            l93 = lignes_l93(elem)
            if not l93:
                continue
            axe = [[depuis_l93(x, y) for x, y in simplifier(l, TOLERANCE_M)] for l in l93]
            touchees = sorted({nom for code, nom, z in communes for l in axe for p in l[::2] + [l[-1]] if z.contient(*p)})
            if not touchees:
                continue
            categorie = champ(elem, "CATEGORIE", "CATEGORIE_")[:1]
            largeur = champ(elem, "LARGEUR", "LARGEUR_SE")
            try:
                largeur = int(float(largeur))
            except ValueError:
                largeur = LARGEURS.get(categorie)
            chaussee = champ(elem, "Chaussee")
            demi_chaussee = float(chaussee) / 2 if chaussee.replace(".", "").isdigit() else 0
            trafic = champ(elem, "TMJA")
            vitesse = champ(elem, "Vitesse")
            features.append({"type": "Feature",
                             "geometry": bande_wgs84(l93, (largeur or 10) + demi_chaussee),
                             "properties": {
                                 "voie": nom_lisible(nom_brut, ferre),
                                 "type_voie": "Voie ferrée" if ferre else "Route",
                                 "categorie": categorie,
                                 "largeur": largeur,
                                 "de": champ(elem, "DEBUTANT") or None,
                                 "a": champ(elem, "FINISSANT") or None,
                                 "trafic": int(trafic) if trafic.isdigit() else None,
                                 "vitesse": int(vitesse) if vitesse.isdigit() else None,
                                 "gestionnaire": champ(elem, "Gestionnai") or None,
                                 "arrete": annee,
                                 "communes": ", ".join(touchees),
                             }})

    sortie = os.path.join(territoire.couches, "risques", "bruit.geojson")
    if not features:
        if os.path.exists(sortie):
            os.remove(sortie)
        print("bruit : aucune voie classée sur ce territoire, pas de fichier")
        return
    # Les moins bruyantes d'abord : les bandes les plus larges (catégories 1, 2) sont
    # dessinées en dernier, en dessous restent visibles grâce à la transparence.
    features.sort(key=lambda f: f["properties"]["categorie"], reverse=True)
    os.makedirs(os.path.dirname(sortie), exist_ok=True)
    with open(sortie, "w", encoding="utf-8") as f:
        json.dump({"type": "FeatureCollection",
                   "source": "DDT de la Sarthe - classement sonore des infrastructures (routes 2025, voies ferrées 2020), data.gouv.fr",
                   "features": features}, f, ensure_ascii=False, separators=(",", ":"))
    print(f"bruit : {len(features)} tronçons -> {sortie}")


if __name__ == "__main__":
    main()

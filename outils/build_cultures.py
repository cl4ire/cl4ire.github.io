"""Cultures des champs : couches/nature/cultures.geojson.

Source : Registre parcellaire graphique (RPG) anonymisé, IGN / ASP, Licence Ouverte 2.0,
servi par le WFS de la Géoplateforme (data.geopf.fr, couche RPG.LATEST:parcelles_graphiques).
Ce sont les déclarations PAC des agriculteurs : une parcelle = une culture principale de l'année.
La version anonymisée ne contient ni le nom ni le numéro de l'exploitant, et on ne garde
que la culture, le groupe de culture, la surface et les mentions bio / prairie permanente.

Usage : python3 outils/build_cultures.py [--territoire geobelinois]
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request

from shapely.geometry import shape, mapping

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import territoires_commun as tc  # noqa: E402

WFS = "https://data.geopf.fr/wfs/ows"
COUCHE = "RPG.LATEST:parcelles_graphiques"
CODES = "RPG.LATEST:codes_cultures"
PAGE = 5000

# Groupes de cultures du RPG regroupés en familles lisibles sur la carte (légende dans js/config.js).
FAMILLES = {
    "1": "cereales", "3": "cereales", "4": "cereales", "14": "cereales",
    "2": "mais",
    "5": "oleagineux", "6": "oleagineux", "7": "oleagineux",
    "8": "legumineuses", "15": "legumineuses",
    "16": "fourrage", "19": "fourrage",
    "18": "prairies", "17": "prairies",
    "20": "vergers", "21": "vergers", "22": "vergers", "23": "vergers",
    "25": "legumes",
    "11": "autres", "9": "autres", "24": "autres", "26": "autres", "28": "autres",
}


def wfs(params):
    p = {"SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetFeature", "OUTPUTFORMAT": "application/json"}
    p.update(params)
    url = WFS + "?" + urllib.parse.urlencode(p)
    for essai in range(4):
        try:
            with urllib.request.urlopen(url, timeout=180) as r:
                return json.load(r)
        except Exception as e:  # le service public répond parfois en 502 : on réessaie
            print(f"  WFS essai {essai + 1} : {e}", flush=True)
            time.sleep(5 * (essai + 1))
    raise RuntimeError("Géoplateforme injoignable")


def tout(params):
    features, debut = [], 0
    while True:
        lot = wfs({**params, "COUNT": PAGE, "STARTINDEX": debut})
        features += lot.get("features", [])
        if len(lot.get("features", [])) < PAGE:
            return features
        debut += PAGE


def libelles():
    codes = {}
    for f in tout({"TYPENAMES": CODES}):
        p = f["properties"]
        codes[p["code_culture"]] = (p["libelle_culture"], p["code_groupe_culture"], p["libelle_groupe_culture"])
    return codes


def arrondir(coords):
    if isinstance(coords[0], (int, float)):
        return [round(coords[0], 5), round(coords[1], 5)]
    return [arrondir(c) for c in coords]


def main():
    ident, _ = tc.separer_argument(sys.argv)
    T = tc.charger(ident)
    epci, _communes = tc.charger_zones(T)
    x0, y0, x1, y1 = epci.boite
    codes = libelles()
    brutes = []
    # Boîte découpée en 4 pour rester sous les limites de pagination du service.
    xm, ym = (x0 + x1) / 2, (y0 + y1) / 2
    for bx0, by0, bx1, by1 in ((x0, y0, xm, ym), (xm, y0, x1, ym), (x0, ym, xm, y1), (xm, ym, x1, y1)):
        lot = tout({"TYPENAMES": COUCHE, "BBOX": f"{by0},{bx0},{by1},{bx1},urn:ogc:def:crs:EPSG::4326"})
        print(f"  {len(lot)} parcelles dans un quart de la boîte", flush=True)
        brutes += lot

    vues, features, sans_libelle = set(), [], set()
    for f in brutes:
        p = f["properties"]
        cle = p.get("num_parcel") or f.get("id")
        if cle in vues:
            continue
        vues.add(cle)
        g = shape(f["geometry"])
        c = g.representative_point()
        if not epci.contient(c.x, c.y):
            continue
        g = g.simplify(0.00002, preserve_topology=True)  # environ 2 m
        if g.is_empty:
            continue
        code = p.get("code_cultu") or ""
        lib, groupe, lib_groupe = codes.get(code, (None, p.get("code_group"), None))
        if lib is None:
            sans_libelle.add(code)
        props = {
            "culture": lib or code,
            "groupe": lib_groupe or "",
            "famille": FAMILLES.get(str(groupe or p.get("code_group")), "autres"),
            "ha": p.get("surf_parc"),
        }
        if p.get("bio"):
            props["bio"] = True
        if p.get("pp"):
            props["prairiePermanente"] = True
        features.append({"type": "Feature", "geometry": {"type": g.geom_type, "coordinates": arrondir(mapping(g)["coordinates"])},
                         "properties": props})
    if not features:
        sys.exit("Aucune parcelle trouvée : fichier existant gardé")
    if sans_libelle:
        print("  codes sans libellé :", sorted(sans_libelle))
    features.sort(key=lambda f: (f["properties"]["famille"], f["properties"]["culture"], json.dumps(f["geometry"]["coordinates"])[:40]))
    chemin = os.path.join(T.couches, "nature", "cultures.geojson")
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    entete = json.dumps({"type": "FeatureCollection", "source": "RPG anonymisé (IGN, ASP), dernière année publiée"},
                        ensure_ascii=False, separators=(",", ":"))[:-1]
    with open(chemin, "w", encoding="utf-8") as fh:
        fh.write(entete + ',"features":[\n' + ",\n".join(json.dumps(f, ensure_ascii=False, separators=(",", ":")) for f in features) + "\n]}\n")
    print(f"{chemin} : {len(features)} parcelles, {os.path.getsize(chemin) // 1024} Ko")


if __name__ == "__main__":
    main()

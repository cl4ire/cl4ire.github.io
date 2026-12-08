#!/usr/bin/env python3
"""Internet fixe et réseau mobile : données ouvertes de l'Arcep (Licence Ouverte 2.0).

Trois fichiers dans <couches>/numerique/ :

- internet_fixe.geojson : chaque immeuble (maison, immeuble, local) du territoire avec les
  technologies d'accès à internet disponibles à son adresse et le meilleur débit possible.
  Source : « Ma connexion internet » (data.arcep.fr/fixe/maconnexioninternet), fichiers
  base_imb (immeubles) et eligibilite (immeuble / opérateur / technologie / classe de débit)
  du département, mis à jour chaque trimestre.
- couverture_4g.geojson : couverture 4G (internet mobile) de chaque opérateur, par niveau
  (très bonne, bonne, limitée). Source : « Mon réseau mobile », cartes de couverture
  théorique déclarées par les opérateurs et vérifiées par l'Arcep
  (data.arcep.fr/mobile/couvertures_theoriques). L'Arcep ne publie pas de carte 5G.
- antennes.geojson : sites mobiles (antennes) avec, pour chaque opérateur présent, la 4G et
  la 5G (et ses bandes de fréquences). Source : « Mon réseau mobile », sites
  (data.arcep.fr/mobile/sites).

Les fichiers nationaux de couverture sont gros (100 à 400 Mo compressés par opérateur) :
ils sont gardés dans un dossier de cache (--cache, /tmp/arcep-cache par défaut) pour qu'un
même lancement serve aux trois territoires.

Dépendances : shapely, pyproj, et 7z (p7zip) ou py7zr pour les archives de couverture.

Usage : python3 outils/build_numerique.py [--territoire <id>] [--cache <dossier>]
"""
import csv
import gzip
import io
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import territoires_commun as tc  # noqa: E402

from pyproj import Transformer  # noqa: E402
from shapely import wkb  # noqa: E402
from shapely.geometry import MultiPolygon, mapping, shape  # noqa: E402
from shapely.ops import unary_union  # noqa: E402
import shapely  # noqa: E402

ARCEP = "https://data.arcep.fr"
FIXE = ARCEP + "/fixe/maconnexioninternet"
COUV = ARCEP + "/mobile/couvertures_theoriques/last/Metropole/00_Metropole/"
SITES = ARCEP + "/mobile/sites/last/"
UA = {"User-Agent": "hirundage-sig/1.0 (cartes locales ouvertes)"}

OPERATEURS_MOBILES = [  # code des fichiers Arcep, code MCC-MNC, nom affiché
    ("OF", "20801", "Orange"),
    ("SFR0", "20810", "SFR"),
    ("BOUY", "20820", "Bouygues Telecom"),
    ("FREE", "20815", "Free"),
]
NIVEAUX = ["TBC", "BC", "CL"]  # du meilleur au moins bon

# Ma connexion internet : classes de débit descendant, de la meilleure à la moins bonne.
CLASSES_DEBIT = ["THD1G", "THD100", "THD30", "BHD8", "HD3", "HD05", "INEL"]
# Technologies : fibre, câble, cuivre (ADSL/VDSL), très haut débit radio, 4G fixe, radio, satellite.
TECHNOS = ["FO", "COAX", "CU", "THDR", "4GF", "HDR", "SAT"]
# Le satellite est proposé partout de la même façon : gardé une seule fois, en tête du fichier
# (« satellite »), plutôt que sur chacun des milliers d'immeubles.
SATELLITE = "SAT"


# ----------------------------------------------------------------------------------------
# Téléchargements
# ----------------------------------------------------------------------------------------

def telecharger(url, chemin):
    if os.path.isfile(chemin) and os.path.getsize(chemin) > 0:
        return chemin
    print("Téléchargement", url, flush=True)
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    partiel = chemin + ".part"
    for essai in range(5):
        try:
            # curl reprend un téléchargement coupé (-C -) : utile pour les gros fichiers.
            if shutil.which("curl"):
                subprocess.run(["curl", "-sSfL", "--retry", "5", "-C", "-", "-o", partiel, url], check=True)
            else:
                with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=600) as r, open(partiel, "wb") as f:
                    shutil.copyfileobj(r, f, 1 << 20)
            os.replace(partiel, chemin)
            return chemin
        except Exception as e:  # noqa: BLE001
            print(f"  échec ({e}), nouvel essai", flush=True)
    sys.exit(f"Impossible de télécharger {url}")


def lister(url):
    """Noms de fichiers listés par une page d'index de data.arcep.fr."""
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
        page = r.read().decode("utf-8", "replace")
    return sorted(set(re.findall(r'href="([^"/?#]+\.(?:csv|csv\.gz|7z))"', page)))


def lister_trimestres(url):
    """Dernier trimestre publié (« 2026_T2 ») dans une page d'index de data.arcep.fr."""
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
        page = r.read().decode("utf-8", "replace")
    trimestres = sorted(set(re.findall(r"(\d{4}_T\d)/", page)))
    return trimestres[-1] if trimestres else ""


def extraire_7z(archive, dossier):
    os.makedirs(dossier, exist_ok=True)
    if shutil.which("7z"):
        subprocess.run(["7z", "x", "-y", "-o" + dossier, archive], check=True, stdout=subprocess.DEVNULL)
    else:
        import py7zr
        with py7zr.SevenZipFile(archive) as z:
            z.extractall(dossier)
    gpkg = [os.path.join(dossier, n) for n in os.listdir(dossier) if n.endswith(".gpkg")]
    if not gpkg:
        sys.exit(f"Pas de .gpkg dans {archive}")
    return gpkg[0]


# ----------------------------------------------------------------------------------------
# Géométrie
# ----------------------------------------------------------------------------------------

VERS_L93 = Transformer.from_crs(4326, 2154, always_xy=True).transform
VERS_WGS = Transformer.from_crs(2154, 4326, always_xy=True).transform
MERC_VERS_WGS = Transformer.from_crs(3857, 4326, always_xy=True).transform


def _proj(fonction, coords):
    import numpy as np
    x, y = fonction(coords[:, 0], coords[:, 1])
    return np.column_stack([x, y])


def geometrie_gpkg(blob):
    """Géométrie shapely d'un blob GeoPackage (en-tête GP + WKB)."""
    drapeaux = blob[3]
    enveloppe = (drapeaux >> 1) & 0b111
    taille_env = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}[enveloppe]
    return wkb.loads(bytes(blob[8 + taille_env:]))


def polygones_seuls(g, aire_min):
    """Garde les polygones d'une géométrie (difference/simplify peuvent laisser des lignes),
    sans les miettes de moins de aire_min m² (artefacts de la simplification)."""
    if g.geom_type == "Polygon":
        parts = [g]
    elif hasattr(g, "geoms"):
        parts = [p for x in g.geoms for p in ([x] if x.geom_type == "Polygon" else list(getattr(x, "geoms", [])))]
    else:
        parts = []
    return MultiPolygon([p for p in parts if p.geom_type == "Polygon" and p.area >= aire_min])


def arrondir(geom, decimales=5):
    def r(c):
        return [round(v, decimales) for v in c]

    def parcourir(x):
        if isinstance(x, (list, tuple)) and x and isinstance(x[0], (int, float)):
            return r(x)
        return [parcourir(e) for e in x]
    g = mapping(geom)
    return {"type": g["type"], "coordinates": parcourir(g["coordinates"])}


def zone_territoire(T, marge_m):
    with open(os.path.join(T.couches, "epci.geojson"), encoding="utf-8") as f:
        epci = shape(json.load(f)["features"][0]["geometry"])
    return shapely.transform(epci, lambda c: _proj(VERS_L93, c)).buffer(marge_m)


# ----------------------------------------------------------------------------------------
# Internet fixe (Ma connexion internet)
# ----------------------------------------------------------------------------------------

def noms_operateurs_fixes(cache):
    chemin = telecharger(FIXE + "/reference/last/operateur/operateur.csv", os.path.join(cache, "operateur.csv"))
    with open(chemin, encoding="utf-8-sig") as f:
        noms = {r["code"]: r["nom"].strip() for r in csv.DictReader(f, delimiter=";")}
    noms.update({"FRTE": "Orange", "SFR0": "SFR", "BOUY": "Bouygues Telecom", "FREE": "Free"})
    return noms


def construire_internet_fixe(T, cache):
    departements = sorted({code[:2] for code in T.communes})
    noms = noms_operateurs_fixes(cache)
    immeubles = {}
    for dep in departements:
        base = telecharger(f"{FIXE}/base_imb/last/departement/base_imb_{dep}.csv.gz", os.path.join(cache, f"base_imb_{dep}.csv.gz"))
        with gzip.open(base, "rt", encoding="utf-8") as f:
            for r in csv.DictReader(f, delimiter=";"):
                if r["imb_code_insee"] not in T.communes:
                    continue
                try:
                    lon, lat = MERC_VERS_WGS(float(r["imb_x"]), float(r["imb_y"]))
                except ValueError:
                    continue
                numero = " ".join(x for x in (r["addr_numero"], r["addr_rep"]) if x and x != "0")
                voie = (r["addr_nom_voie"] or r["addr_nom_ld"]).strip()
                voie = voie[:1].upper() + voie[1:]
                immeubles[r["imb_id"]] = {
                    "coord": [round(lon, 5), round(lat, 5)],
                    "adresse": " ".join(x for x in (numero, voie) if x).strip(),
                    "commune": T.communes[r["imb_code_insee"]],
                    "locaux": int(r["imb_nbr_logloc"] or 0) or 1,
                    "offres": {},  # techno -> {classe: [opérateurs]}
                }
    for dep in departements:
        elig = telecharger(f"{FIXE}/eligibilite/last/departement/actuel_{dep}.csv.gz", os.path.join(cache, f"actuel_{dep}.csv.gz"))
        with gzip.open(elig, "rt", encoding="utf-8") as f:
            for r in csv.DictReader(f, delimiter=";"):
                imb = immeubles.get(r["imb_id"])
                if not imb:
                    continue
                techno, classe = r["code_techno"], r["classe_debit_descendant"]
                ops = imb["offres"].setdefault(techno, {}).setdefault(classe, [])
                nom = noms.get(r["code_operateur"], r["code_operateur"])
                if nom not in ops:
                    ops.append(nom)

    def rang_classe(c):
        return CLASSES_DEBIT.index(c) if c in CLASSES_DEBIT else len(CLASSES_DEBIT)

    # Les combinaisons « technologie, débit, opérateurs » se répètent d'un immeuble à l'autre :
    # elles sont listées une fois dans « offres » (en tête du fichier), chaque immeuble ne
    # garde que leurs numéros (js/config.js les remet en clair au chargement).
    offres, index_offres = [], {}
    satellite = {}
    features = []
    for imb in immeubles.values():
        props = {"adresse": imb["adresse"], "commune": imb["commune"]}
        if imb["locaux"] > 1:
            props["locaux"] = imb["locaux"]
        numeros = []
        meilleure, a_satellite = "aucune", False
        for techno in TECHNOS:
            if techno not in imb["offres"]:
                continue
            classe = min(imb["offres"][techno], key=rang_classe)
            if classe == "INEL":
                continue
            offre = {"techno": techno, "debit": classe, "operateurs": sorted(imb["offres"][techno][classe])}
            if techno == SATELLITE:
                cle = json.dumps(offre, sort_keys=True, ensure_ascii=False)
                satellite[cle] = satellite.get(cle, 0) + 1
                a_satellite = True
                continue
            if meilleure == "aucune":
                meilleure = techno
            cle = json.dumps(offre, sort_keys=True, ensure_ascii=False)
            if cle not in index_offres:
                index_offres[cle] = len(offres)
                offres.append(offre)
            numeros.append(index_offres[cle])
        props["meilleure"] = meilleure if meilleure != "aucune" else ("SAT" if a_satellite else "aucune")
        props["offres"] = numeros
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": imb["coord"]}, "properties": props})
    features.sort(key=lambda f: (f["properties"]["commune"], f["properties"]["adresse"]))
    # Offre satellite la plus courante sur le territoire (en pratique la même partout).
    offre_sat = json.loads(max(satellite, key=satellite.get)) if satellite else None
    return features, offres, offre_sat


def gpkg_operateur(code, cache):
    """Chemin du GeoPackage 4G data de l'opérateur (téléchargé et extrait au besoin)."""
    dossier = os.path.join(cache, f"4G_{code}")
    if os.path.isdir(dossier):
        existant = [os.path.join(dossier, n) for n in os.listdir(dossier) if n.endswith(".gpkg")]
        if existant:
            return existant[0]
    nom = next((n for n in lister(COUV) if re.search(rf"_couv_Metropole_{code}_4G_data\.gpkg\.7z$", n)), None)
    if not nom:
        sys.exit(f"Carte 4G de {code} introuvable dans {COUV}")
    archive = telecharger(COUV + nom, os.path.join(cache, nom))
    gpkg = extraire_7z(archive, dossier)
    os.remove(archive)  # garder seulement le .gpkg extrait (gros fichiers)
    return gpkg


def construire_couverture(T, cache):
    zone = zone_territoire(T, 300)
    minx, miny, maxx, maxy = zone.bounds
    features = []
    for code, _, nom in OPERATEURS_MOBILES:
        gpkg = gpkg_operateur(code, cache)
        con = sqlite3.connect(gpkg)
        table = con.execute("select table_name from gpkg_contents where data_type='features'").fetchone()[0]
        rtree = f"rtree_{table}_geom"
        lignes = con.execute(
            f'select t.niveau, t.geom, t.date from "{table}" t join "{rtree}" r on r.id = t.fid '
            "where r.maxx >= ? and r.minx <= ? and r.maxy >= ? and r.miny <= ?", (minx, maxx, miny, maxy)).fetchall()
        date = max((l[2] for l in lignes), default="")
        par_niveau = {}
        for niveau, blob, _ in lignes:
            g = geometrie_gpkg(blob).intersection(zone)
            if not g.is_empty:
                par_niveau.setdefault(niveau, []).append(g)
        deja = None
        # Niveaux rendus disjoints (du meilleur au moins bon) : un point n'a qu'un niveau.
        for niveau in NIVEAUX:
            if niveau not in par_niveau:
                continue
            g = unary_union(par_niveau[niveau])
            if deja is not None:
                g = g.difference(deja)
            deja = g if deja is None else unary_union([deja, g])
            g = polygones_seuls(g.simplify(35, preserve_topology=True).buffer(0), 8000)
            if g.is_empty:
                continue
            features.append({"type": "Feature", "geometry": arrondir(shapely.transform(g, lambda c: _proj(VERS_WGS, c))),
                             "properties": {"operateur": nom, "code": code, "niveau": niveau, "date": date}})
        con.close()
        print(f"  {nom} : {len([f for f in features if f['properties']['code'] == code])} niveaux, carte au {date}", flush=True)
    return features


def construire_antennes(T, cache):
    nom = next((n for n in lister(SITES) if n.endswith("_sites_Metropole.csv")), None)
    if not nom:
        sys.exit(f"Liste des sites introuvable dans {SITES}")
    chemin = telecharger(SITES + nom, os.path.join(cache, nom))
    zone = zone_territoire(T, 3000)  # les antennes juste à côté servent aussi le territoire
    noms = {mcc: n for _, mcc, n in OPERATEURS_MOBILES}
    sites = {}
    with open(chemin, "rb") as f:
        brut = f.read()
    try:
        texte = brut.decode("utf-8-sig")
    except UnicodeDecodeError:  # certains millésimes sont en Windows-1252
        texte = brut.decode("cp1252")
    if True:
        for r in csv.DictReader(io.StringIO(texte), delimiter=";"):
            try:
                lat, lon = float(r["latitude"].replace(",", ".")), float(r["longitude"].replace(",", "."))
            except ValueError:
                continue
            x, y = VERS_L93(lon, lat)
            if not zone.contains(shape({"type": "Point", "coordinates": [x, y]})):
                continue
            # Un même pylône partagé entre opérateurs : regroupé par position (au mètre près).
            cle = (round(lat, 4), round(lon, 4))
            site = sites.setdefault(cle, {"coord": [round(lon, 5), round(lat, 5)], "commune": r["nom_com"], "operateurs": []})
            bandes = [b for b, champ in (("700 MHz", "site_5g_700_m_hz"), ("800 MHz", "site_5g_800_m_hz"),
                                         ("1800 MHz", "site_5g_1800_m_hz"), ("2100 MHz", "site_5g_2100_m_hz"),
                                         ("3,5 GHz", "site_5g_3500_m_hz")) if r.get(champ) == "1"]
            site["operateurs"].append({
                "nom": noms.get(r["code_op"], r["nom_op"]),
                "g4": r["site_4g"] == "1",
                "g5": r["site_5g"] == "1",
                "bandes5g": bandes,
            })
    features = []
    for site in sites.values():
        ops = sorted(site["operateurs"], key=lambda o: o["nom"])
        g5 = [o for o in ops if o["g5"]]
        type_site = "5g35" if any("3,5 GHz" in o["bandes5g"] for o in g5) else ("5g" if g5 else ("4g" if any(o["g4"] for o in ops) else "2g3g"))
        features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": site["coord"]},
                         "properties": {"commune": site["commune"], "type": type_site, "operateurs": ops,
                                        "nom": "Antenne " + " · ".join(o["nom"] for o in ops)}})
    features.sort(key=lambda f: (f["properties"]["commune"], f["geometry"]["coordinates"]))
    return features, re.match(r"(\d{4}_T\d)", nom).group(1)


def ecrire(chemin, features, **meta):
    os.makedirs(os.path.dirname(chemin), exist_ok=True)
    # Une feature par ligne : fichier compact, mais des différences lisibles d'un trimestre à l'autre.
    entete = json.dumps({"type": "FeatureCollection", **meta}, ensure_ascii=False, separators=(",", ":"))[:-1]
    lignes = [json.dumps(f, ensure_ascii=False, separators=(",", ":")) for f in features]
    with open(chemin, "w", encoding="utf-8") as f:
        f.write(entete + ',"features":[\n' + ",\n".join(lignes) + "\n]}\n")
    print(f"{chemin} : {len(features)} objets, {os.path.getsize(chemin) // 1024} Ko", flush=True)


def main():
    ident, args = tc.separer_argument(sys.argv)
    cache = "/tmp/arcep-cache"
    if "--cache" in args:
        cache = args[args.index("--cache") + 1]
    T = tc.charger(ident)
    dossier = os.path.join(T.couches, "numerique")

    fixe, offres, satellite = construire_internet_fixe(T, cache)
    trimestre_fixe = lister_trimestres(FIXE + "/base_imb/")
    ecrire(os.path.join(dossier, "internet_fixe.geojson"), fixe, offres=offres, satellite=satellite, trimestre=trimestre_fixe)

    antennes, trimestre = construire_antennes(T, cache)
    ecrire(os.path.join(dossier, "antennes.geojson"), antennes, trimestre=trimestre)

    couverture = construire_couverture(T, cache)
    ecrire(os.path.join(dossier, "couverture_4g.geojson"), couverture)


if __name__ == "__main__":
    main()

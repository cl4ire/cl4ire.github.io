"""Horaires prévus des cars Aléop : couches/mobilite/horaires_aleop.json.

Source : GTFS du réseau Aléop, Région Pays de la Loire (donnees.paysdelaloire.fr, référencé sur
transport.data.gouv.fr, Licence Ouverte). Ce sont les horaires théoriques (prévus), pas le
temps réel. On ne garde que les arrêts de la couche « Arrêts de bus (ALÉOP) » du territoire.

Format du fichier produit, lu par js/config.js (prochainsDepartsAleop) :
  services : {id: [jours "1111100" (lundi→dimanche), début AAAAMMJJ, fin AAAAMMJJ, [dates ajoutées], [dates retirées]]}
  arrets   : {stop_id: [[heure "HH:MM", ligne, direction, service], ...]} triés par heure
  lignes   : {ligne: couleur}

Usage : python3 outils/build_horaires_aleop.py [--territoire geobelinois] [--zip chemin/pdl.zip]
"""
import csv
import io
import json
import os
import sys
import time
import urllib.request
import zipfile
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import territoires_commun as tc  # noqa: E402

GTFS = "https://donnees.paysdelaloire.fr/data/pdl.zip"
CACHE = "/tmp/aleop-gtfs.zip"


def telecharger(chemin):
    if os.path.exists(chemin) and time.time() - os.path.getmtime(chemin) < 6 * 3600:
        return chemin
    for essai in range(5):
        try:
            with urllib.request.urlopen(GTFS, timeout=300) as r, open(chemin + ".part", "wb") as f:
                f.write(r.read())
            os.replace(chemin + ".part", chemin)
            return chemin
        except Exception as e:
            print(f"  GTFS essai {essai + 1} : {e}", flush=True)
            time.sleep(5 * (essai + 1))
    raise RuntimeError("GTFS Aléop injoignable")


def lire(z, nom):
    with z.open(nom) as f:
        yield from csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))


def direction(headsign):
    """« Le Mans > Château-du-Loir » -> « Château-du-Loir » : le terminus suffit."""
    h = (headsign or "").strip()
    return h.split(">")[-1].strip() if ">" in h else h


def main():
    ident, args = tc.separer_argument(sys.argv)
    T = tc.charger(ident)
    chemin = args[args.index("--zip") + 1] if "--zip" in args else telecharger(CACHE)
    with open(os.path.join(T.couches, "mobilite", "arretsALEOP.geojson"), encoding="utf-8") as f:
        voulus = {str(ft["properties"].get("id")) for ft in json.load(f)["features"] if ft["properties"].get("id")}
    z = zipfile.ZipFile(chemin)
    # La couche montre parfois la « zone d'arrêt » (les deux quais d'une même place) : ses
    # horaires sont ceux de ses quais réunis.
    enfants = defaultdict(list)
    for r in lire(z, "stops.txt"):
        if r.get("parent_station") in voulus:
            enfants[r["parent_station"]].append(r["stop_id"])
    voulus_et_quais = voulus | {e for liste in enfants.values() for e in liste}

    passages = defaultdict(list)
    trips_utiles = set()
    for r in lire(z, "stop_times.txt"):
        if r["stop_id"] in voulus_et_quais and r.get("pickup_type", "0") in ("", "0", "2", "3"):
            # pickup_type 1 = descente seulement : on n'affiche pas un départ où l'on ne peut pas monter.
            passages[r["trip_id"]].append((r["stop_id"], (r["departure_time"] or r["arrival_time"])[:5]))
            trips_utiles.add(r["trip_id"])
    routes = {r["route_id"]: r for r in lire(z, "routes.txt")}
    trips = {r["trip_id"]: r for r in lire(z, "trips.txt") if r["trip_id"] in trips_utiles}

    arrets, services_utiles, lignes = defaultdict(list), set(), {}
    for trip_id, liste in passages.items():
        t = trips.get(trip_id)
        if not t:
            continue
        route = routes.get(t["route_id"], {})
        ligne = route.get("route_short_name") or t["route_id"]
        lignes[ligne] = "#" + (route.get("route_color") or "2F6F8F")
        services_utiles.add(t["service_id"])
        for stop_id, heure in liste:
            arrets[stop_id].append([heure, ligne, direction(t.get("trip_headsign")), t["service_id"]])

    for parent, quais in enfants.items():
        for q in quais:
            arrets[parent] += arrets.get(q, [])
    for q in list(arrets):
        if q not in voulus:
            del arrets[q]
    arrets = defaultdict(list, {k: v for k, v in arrets.items() if v})

    services = {}
    for r in lire(z, "calendar.txt"):
        if r["service_id"] in services_utiles:
            jours = "".join(r[j] for j in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"))
            services[r["service_id"]] = [jours, r["start_date"], r["end_date"], [], []]
    for r in lire(z, "calendar_dates.txt"):
        if r["service_id"] in services_utiles:
            s = services.setdefault(r["service_id"], ["0000000", "", "", [], []])
            s[3 if r["exception_type"] == "1" else 4].append(r["date"])
    # Identifiants courts pour alléger le fichier.
    courts = {sid: str(i) for i, sid in enumerate(sorted(services))}
    for stop_id in arrets:
        uniques = {tuple(p[:3]) + (courts.get(p[3], p[3]),) for p in arrets[stop_id]}
        arrets[stop_id] = sorted(list(p) for p in uniques)
    if not arrets:
        sys.exit("Aucun horaire trouvé pour les arrêts du territoire : fichier existant gardé")
    with z.open("feed_info.txt") as f:
        info = next(csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")), {})
    sortie = {"source": "Région Pays de la Loire, GTFS Aléop", "valideJusquau": info.get("feed_end_date", ""),
              "lignes": dict(sorted(lignes.items())), "services": {courts[s]: v for s, v in services.items()},
              "arrets": dict(sorted(arrets.items()))}
    dest = os.path.join(T.couches, "mobilite", "horaires_aleop.json")
    with open(dest, "w", encoding="utf-8") as f:
        json.dump(sortie, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    print(f"{dest} : {len(arrets)} arrêts sur {len(voulus)}, {sum(len(v) for v in arrets.values())} passages, "
          f"{len(services)} calendriers, {os.path.getsize(dest) // 1024} Ko")


if __name__ == "__main__":
    main()

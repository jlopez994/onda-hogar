"""Regenera plantilla_movistar.py con el dial de Movistar Plus+ (API del reproductor web, campo `Dial`).

    python3 tools/movistar.py

Solo guarda nombre y dial. El dial 9 es la autonómica de cada región: entra cualquiera de ellas.
"""
import datetime
import json
import os
import urllib.request

URL = "https://ottcache.dof6.com/movistarplus/webplayer/OTT/contents/channels?mdrm=true&tlsstream=true&demarcation={}"
MADRID = 19
# Regiones con autonómica en el dial 9 (las demás no ponen nada ahí).
REGIONES = (1, 4, 6, 10, 12, 15, 19, 24, 32, 34, 35, 36, 37, 38)
REGIONAL = 9
# Cómo suelen llamarse en las listas IPTV los canales cuyo nombre en Movistar no casa solo (un «1» de más ya casa).
ALIAS = {
    "Movistar Plus": ("Movistar Plus+", "#0"),
    "M+ Vamos": ("Vamos",),
    "Factoría de Ficción": ("FDF",),
    "TRECE": ("13 TV",),
    "SciFi": ("SyFy",),
    "M+ LALIGA": ("M+ LaLiga TV", "M+ LaLiga TV 1", "LaLiga TV"),
    "M+ LALIGA 2": ("M+ LaLiga TV 2",),
    "M+ LALIGA 3": ("M+ LaLiga TV 3",),
    "M+ LALIGA 4": ("M+ LaLiga TV 4",),
    "DAZN LALIGA": ("DAZN LaLiga 1",),
    "LALIGA TV HYPERMOTION": ("LaLiga Hypermotion", "LaLiga Hypermotion 1"),
    "LALIGA TV HYPERMOTION 2": ("LaLiga Hypermotion 2",),
    "LALIGA TV HYPERMOTION 3": ("LaLiga Hypermotion 3",),
    "Clan TVE": ("Clan",),
    "24 Horas": ("24h",),
    "Teledeporte": ("TDP",),
    "National Geographic": ("Nat Geo",),
    "CNN Int": ("CNN International",),
}


def fetch(region: int) -> list[dict]:
    req = urllib.request.Request(URL.format(region), headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return [c for c in json.load(resp) if type(c.get("Dial")) is int and c.get("Nombre")]


def main() -> None:
    rows = {}
    for c in fetch(MADRID):
        if c["Dial"] != REGIONAL:
            name = " ".join(c["Nombre"].split())
            rows[c["Dial"]] = (name, *ALIAS.get(name, ()))
    rows[REGIONAL] = tuple(dict.fromkeys(c["Nombre"] for r in REGIONES for c in fetch(r) if c["Dial"] == REGIONAL))
    lines = [f"    ({dial}, {names!r})," for dial, names in sorted(rows.items())]
    out = os.path.join(os.path.dirname(__file__), "..", "onda", "canales", "plantilla_movistar.py")
    with open(out, "w", encoding="utf-8") as f:
        f.write('"""Dial de Movistar Plus+ (lo genera tools/movistar.py: no editar a mano). (dial, (nombre, alias…)).\n\n'
                'El dial 9 es la autonómica de cada región: va ahí la única que haya."""\n\n'
                f'NOMBRE = "Movistar Plus+"\nFECHA = "{datetime.date.today().isoformat()}"\n'
                "CANALES = (\n" + "\n".join(lines) + "\n)\n")


if __name__ == "__main__":
    main()

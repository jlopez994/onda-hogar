"""Quién importa a quién. Si falla, la pieza está en el sitio equivocado.

python tests/test_arquitectura.py        (o pytest tests/test_arquitectura.py)
"""
import ast
import pathlib
import unittest

RAIZ = pathlib.Path(__file__).parents[1]
CARPETAS = ("api", "canales", "comun", "video")
PAQUETES = {"onda", *(f"onda.{c}" for c in CARPETAS)}
# Uno por tema de la API: no se conocen entre sí, salvo que cambiar de origen parte de lo que se está viendo.
TEMAS = {f"api.{t}" for t in ("directo", "fuentes", "grabar", "panel", "informe", "remoto", "cortes")}
CRUCES = {("api.fuentes", "api.directo")}


def importa(fichero: pathlib.Path) -> set[str]:
    """Lo que importa, también dentro de funciones: los de casa como `carpeta.modulo`; los demás, su primer nombre."""
    salida = set()
    for n in ast.walk(ast.parse(fichero.read_text(encoding="utf-8"))):
        if isinstance(n, ast.Import):
            salida |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            paquete = n.module or ""
            salida |= {f"{paquete}.{a.name}" for a in n.names} if paquete in PAQUETES else {paquete}
    return {m.removeprefix("onda.") if m.startswith("onda.") else m.split(".")[0] for m in salida}


FICHEROS = {".".join(f.relative_to(RAIZ / "onda").with_suffix("").parts): f
            for f in (RAIZ / "onda").rglob("*.py") if f.name != "__init__.py"}
IMPORTS = {m: importa(f) for m, f in FICHEROS.items()}


def carpetas_de(carpeta: str) -> set[str]:
    return {i.split(".")[0] for m, imports in IMPORTS.items() if m.startswith(f"{carpeta}.") for i in imports} & set(CARPETAS)


class Arquitectura(unittest.TestCase):
    def test_cada_modulo_en_su_carpeta(self):
        self.assertEqual({m.split(".")[0] for m in FICHEROS}, set(CARPETAS))
        self.assertLessEqual(TEMAS, set(FICHEROS))

    def test_nadie_importa_el_servidor(self):
        self.assertEqual([m for m, i in IMPORTS.items() if "server" in i], [])

    def test_lo_comun_no_conoce_lo_demas_ni_nadie_conoce_la_api(self):
        self.assertEqual(carpetas_de("comun"), {"comun"})
        self.assertNotIn("api", carpetas_de("canales") | carpetas_de("video"))

    def test_los_temas_no_se_conocen(self):
        self.assertEqual({(a, b) for a in TEMAS for b in IMPORTS[a] & TEMAS}, CRUCES)

    def test_lo_puro_no_habla_con_nadie(self):
        for modulo in ("canales.origenes", "canales.numeracion", "canales.clasificar", "canales.culpable", "video.pistas"):
            self.assertFalse(IMPORTS[modulo] & {"urllib", "http", "socket", "subprocess", "threading", "comun.dispatcharr"}, modulo)

    def test_solo_dispatcharr_abre_conexiones(self):
        abren = {m for m, f in {**FICHEROS, "server": RAIZ / "server.py"}.items() if "urlopen(" in f.read_text(encoding="utf-8")}
        self.assertEqual(abren, {"comun.dispatcharr"})


if __name__ == "__main__":
    unittest.main()

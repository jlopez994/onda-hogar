"""Quién importa a quién. Si falla, la pieza está en el sitio equivocado (o falta en el Dockerfile).

python test_arquitectura.py        (o pytest test_arquitectura.py)
"""
import ast
import pathlib
import unittest

RAIZ = pathlib.Path(__file__).parent
MODULOS = {f.stem: f for f in RAIZ.glob("*.py") if not f.stem.startswith("test_")}
# Una por tema de la API: no se conocen entre sí, salvo que cambiar de origen parte de lo que se está viendo.
TEMAS = {"directo", "fuentes", "grabar", "panel", "informe", "remoto"}
CRUCES = {("fuentes", "directo")}


def importa(modulo: str) -> set[str]:
    salida = set()
    for n in ast.walk(ast.parse(MODULOS[modulo].read_text(encoding="utf-8"))):
        if isinstance(n, ast.Import):
            salida |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            salida.add(n.module.split(".")[0])
    return salida


class Arquitectura(unittest.TestCase):
    def test_nadie_importa_el_servidor(self):
        self.assertEqual([m for m in MODULOS if "server" in importa(m)], [])

    def test_los_temas_no_se_conocen(self):
        self.assertEqual({(a, b) for a in TEMAS for b in importa(a) & TEMAS}, CRUCES)

    def test_lo_puro_no_habla_con_nadie(self):
        for modulo in ("origenes", "numeracion", "clasificar"):
            self.assertFalse(importa(modulo) & {"urllib", "http", "socket", "subprocess", "threading", "dispatcharr"}, modulo)

    def test_solo_dispatcharr_abre_conexiones(self):
        abren = {m for m, f in MODULOS.items() if "urlopen(" in f.read_text(encoding="utf-8")}
        self.assertEqual(abren, {"dispatcharr"})

    def test_la_imagen_lleva_todos_los_modulos(self):
        docker = RAIZ / "Dockerfile"
        if not docker.exists():
            self.skipTest("dentro de la imagen no hay Dockerfile")
        texto = docker.read_text(encoding="utf-8")
        self.assertEqual([m for m in MODULOS if f" {m}.py" not in texto], [])


if __name__ == "__main__":
    unittest.main()

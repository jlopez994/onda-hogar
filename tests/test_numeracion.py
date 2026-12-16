"""Tests de numeracion.py: python tests/test_numeracion.py"""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.canales import numeracion as nu  # noqa: E402
from onda.canales.clasificar import Rules  # noqa: E402

DIALS = ((1, ("LA 1",)), (9, ("Telemadrid", "TV3")), (11, ("M+ Vamos", "Vamos")), (63, ("M+ Deportes",)))


def ch(cid, name, number, **extra):
    return {"id": cid, "name": name, "channel_number": number, "auto_created": False, **extra}


def moves(channels, rules=Rules(), dials=DIALS):
    return [(m["name"], m["from"], m["to"], m["dial"]) for m in nu.plan(channels, dials, rules)]


class Plan(unittest.TestCase):
    def test_cada_uno_a_su_dial_con_alias_y_con_un_1_de_mas(self):
        self.assertEqual(moves([ch(1, "ES: La 1 HD", 5.0), ch(2, "Vamos", 50.0), ch(3, "M+ Deportes 1", 70.0)]),
                         [("ES: La 1 HD", 5, 1, True), ("Vamos", 50, 11, True), ("M+ Deportes 1", 70, 63, True)])

    def test_el_que_estorba_sube_al_primer_libre_por_encima_del_suyo(self):
        # El 2 está ocupado y el 3 lo deja libre «LA 1», que se va al 1.
        self.assertEqual(moves([ch(1, "Otro", 1.0), ch(2, "Dos", 2.0), ch(3, "LA 1", 3.0)]),
                         [("LA 1", 3, 1, True), ("Otro", 1, 3, False)])

    def test_nunca_toca_automaticos_ni_ignorados_ni_usa_sus_numeros(self):
        rules = Rules(ignore=((10, 12),))
        channels = [ch(1, "LA 1", 20.0), ch(2, "Auto", 1.0, auto_created=True), ch(3, "M+ Vamos", 30.0),
                    ch(4, "M+ Deportes", 11.0)]
        self.assertEqual(moves(channels, rules), [])
        # Quien deja libre un dial no salta a un rango ignorado.
        self.assertEqual(moves([ch(1, "X", 9.0), ch(2, "Telemadrid", 40.0)], Rules(ignore=((10, 12),))),
                         [("Telemadrid", 40, 9, True), ("X", 9, 13, False)])

    def test_dos_canales_para_un_dial_no_mueve_ninguno(self):
        self.assertEqual(moves([ch(1, "Telemadrid", 40.0), ch(2, "TV3", 41.0)]), [])
        self.assertEqual(moves([ch(1, "LA 1", 40.0), ch(2, "LA 1 HD", 41.0)]), [])
        self.assertEqual(moves([ch(1, "TV3", 41.0)]), [("TV3", 41, 9, True)])

    def test_numeros_con_decimales_no_estorban_ni_se_confunden(self):
        self.assertEqual(moves([ch(1, "Otro", 1.5), ch(2, "LA 1", 7.0)]), [("LA 1", 7, 1, True)])
        self.assertEqual(moves([ch(1, "LA 1", 1.5)]), [("LA 1", 1.5, 1, True)])

    def test_ya_en_su_sitio_no_se_mueve(self):
        self.assertEqual(moves([ch(1, "LA 1", 1.0), ch(2, "M+ Vamos", 11.0)]), [])


class Vista(unittest.TestCase):
    def test_id_cambia_con_los_movimientos(self):
        a = nu.preview(nu.plan([ch(1, "LA 1", 5.0)], DIALS, Rules()), 1)
        b = nu.preview(nu.plan([ch(1, "LA 1", 6.0)], DIALS, Rules()), 1)
        c = nu.preview(nu.plan([ch(1, "LA 1", 5.0), ch(2, "Otro", 1.0)], DIALS, Rules()), 1)
        self.assertEqual(a["id"], b["id"])  # mismo destino
        self.assertNotEqual(a["id"], c["id"])
        self.assertEqual(a["moves"], [{"channel": "LA 1", "from": 5, "to": 1, "dial": True}])

    def test_la_plantilla_tiene_diales_unicos_y_nombres(self):
        dials = [d for d, _ in nu.PLANTILLA.CANALES]
        self.assertEqual(len(dials), len(set(dials)))
        self.assertTrue(all(names and all(names) for _, names in nu.PLANTILLA.CANALES))
        self.assertEqual(dict(nu.PLANTILLA.CANALES)[1][0], "LA 1")


if __name__ == "__main__":
    unittest.main(verbosity=2)

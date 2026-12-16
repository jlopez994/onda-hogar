"""Selftest de clasificar.py: qué orígenes se juntan, qué canales se crean y qué no se toca nunca.

python tests/test_clasificar.py        (o pytest tests/test_clasificar.py)
"""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.canales import clasificar as c  # noqa: E402

GROUPS = {10: "XX| NACIONALES", 11: "XX| DEPORTES", 20: "YY| NACIONALES", 30: "XX| EVENTOS PPV"}


def s(sid, name, group=10, account=1, **extra):
    return {"id": sid, "name": name, "channel_group": group, "m3u_account": account, **extra}


def ch(cid, name, streams, number=None, **extra):
    return {"id": cid, "uuid": f"uuid-{cid}", "name": name, "channel_number": float(number or cid), "streams": streams,
            "auto_created": False, **extra}


RULES = c.load_rules('grupos = "^XX\\\\|"\nexcluir = "PPV"\n')


class Clave(unittest.TestCase):
    def test_sin_prefijo_calidades_ni_tildes(self):
        self.assertEqual(c.key("XX: Canal Uno ᴿᴬᵂ"), "CANALUNO")
        self.assertEqual(c.key("AB| CANAL UNO ᵁᴴᴰ ³⁸⁴⁰ᴾ"), "CANALUNO")
        self.assertEqual(c.key("Z+: Canal Uno HEVC (XX)"), "CANALUNO")
        self.assertEqual(c.key("CANAL UNO ⁽ᴮᴷ⁾ (2MB)"), "CANALUNO")
        self.assertEqual(c.key("✶ ACCIÓN 1080P 50FPS ✶"), "ACCION")

    def test_un_parentesis_que_no_es_calidad_se_queda(self):
        self.assertNotEqual(c.key("CANAL UNO (NORTE)"), c.key("CANAL UNO"))

    def test_nombre_bonito(self):
        self.assertEqual(c.pretty("XX: Canal  Uno ᴴᴰ"), "Canal Uno")


class Configuracion(unittest.TestCase):
    def test_vacia_no_clasifica(self):
        rules = c.load_rules("")
        self.assertIsNone(rules.groups)
        self.assertFalse(rules.create)

    def test_completa(self):
        rules = c.load_rules('grupos = "^XX"\ncrear = true\nprimer_numero = 500\nignorar = ["100-199", "7"]\n'
                             '[[canal]]\nnombre = "Uno"\ncoincide = "CANALUNO|UNO"\nnumero = 1\nicono = "http://i/1.png"\n')
        self.assertTrue(rules.create)
        self.assertEqual(rules.ignore, ((100, 199), (7, 7)))
        self.assertTrue(rules.fixed[0].match.match("CANALUNO") and not rules.fixed[0].match.match("CANALUNO2"))
        self.assertTrue(rules.ignored({"channel_number": 150.0}) and not rules.ignored({"channel_number": 200}))

    def test_errores_claros(self):
        for text in ('grupos = "("', "crear = 1", 'ignorar = ["9-1"]', "[[canal]]\nnumero = 1", "primer_numero = -3",
                     '[[canal]]\nnombre = "A"\n[[canal]]\nnombre = "A"', "no es toml ="):
            with self.subTest(text=text), self.assertRaises(ValueError):
                c.load_rules(text)


    def test_la_de_la_app_completa_y_estricta(self):
        conf = c.config_from({"grupos_lista": ["XX| NACIONALES"], "ignorar": ["1100 - 1199"],
                              "canal": [{"nombre": "Uno", "numero": 1}]})
        self.assertEqual(conf, {"grupos_lista": ["XX| NACIONALES"], "grupos": None, "excluir": None, "crear": False,
                                "primer_numero": None, "ignorar": ["1100 - 1199"],
                                "canal": [{"nombre": "Uno", "coincide": None, "numero": 1, "grupo": None, "epg": None,
                                           "icono": None}]})
        self.assertEqual(c.config_from(conf), conf)  # ida y vuelta
        self.assertEqual(c.rules_from(conf).ignore, ((1100, 1199),))
        for bad in ({"grupo": "^XX"}, {"canal": [{"nombre": "A", "numro": 1}]}, {"grupos": "x" * 501},
                    {"canal": [{"nombre": "A", "icono": "file:///etc/passwd"}]},
                    {"canal": [{"nombre": "A", "coincide": "(?i)LA1"}]}, {"grupos_lista": [""]}, [],
                    {"grupos_lista": "XX"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                c.config_from(bad)

    def test_grupos_por_nombre_exacto_sin_regex(self):
        rules = c.rules_from(c.config_from({"grupos_lista": ["xx| nacionales"], "excluir": "PPV"}))
        self.assertTrue(rules.in_scope("XX| NACIONALES"))
        self.assertFalse(rules.in_scope("XX| NACIONALES 2") or rules.in_scope("XX| DEPORTES"))
        streams = [s(1, "XX: UNO"), s(2, "XX: UNO", account=2), s(3, "XX: UNO", group=11)]
        self.assertEqual(c.classify([ch(1, "Uno", [1])], streams, GROUPS, rules, {})["members"], {1: [1, 2]})


class Clasificar(unittest.TestCase):
    def test_completa_con_otro_proveedor_sin_tocar_lo_de_fuera(self):
        streams = [s(1, "XX: CANAL UNO HD"), s(2, "XX: CANAL UNO", account=2), s(3, "YY: CANAL UNO", group=20),
                   s(4, "XX: CANAL UNO", group=30), s(5, "XX: CANAL UNO SD", is_stale=True)]
        plan = c.classify([ch(1, "Canal 1", [1])], streams, GROUPS, RULES, {})
        self.assertEqual(plan["members"], {1: [1, 2]})
        self.assertEqual(plan["state"]["1"], {"uuid": "uuid-1", "propio": False, "vistos": [1, 2], "quitados": []})
        self.assertEqual(plan["create"], [])  # sin `crear`

    def test_aprende_las_claves_de_lo_que_ya_tiene(self):
        streams = [s(1, "XX: DEPORTES UNO"), s(2, "XX: DEPORTES 1", account=2), s(3, "XX: DEPORTES UNO", account=3)]
        plan = c.classify([ch(1, "Mi deporte", [1])], streams, GROUPS, RULES, {})
        self.assertEqual(plan["members"], {1: [1, 3]})

    def test_no_vuelve_a_poner_lo_que_se_quito_a_mano(self):
        streams = [s(1, "XX: UNO"), s(2, "XX: UNO", account=2)]
        state = {"1": {"uuid": "uuid-1", "propio": False, "vistos": [1, 2], "quitados": []}}
        plan = c.classify([ch(1, "Uno", [1])], streams, GROUPS, RULES, state)
        self.assertEqual(plan["members"], {})
        self.assertEqual(plan["state"]["1"]["quitados"], [2])

    def test_reagrupar_devuelve_lo_quitado_a_mano_y_lo_cuenta(self):
        streams = [s(1, "XX: UNO"), s(2, "XX: UNO", account=2), s(3, "XX: DOS"), s(4, "XX: DOS", account=2)]
        state = {"1": {"uuid": "uuid-1", "propio": False, "vistos": [1, 2], "quitados": []}}
        channels = [ch(1, "Uno", [1]), ch(5, "Viejo", [], propio=True)]
        state["5"] = {"uuid": "uuid-5", "propio": True, "vistos": [], "quitados": []}
        rules = c.load_rules('grupos = "^XX"\ncrear = true\nprimer_numero = 100\n')
        plan = c.classify(channels, streams, GROUPS, rules, state, regroup=True)
        self.assertEqual(plan["members"], {1: [1, 2]})
        self.assertEqual(plan["undone"], [(1, 2)])
        self.assertEqual(plan["state"]["1"]["quitados"], [])
        p = c.preview(plan, channels, {x["id"]: x for x in streams})
        self.assertEqual({k: v for k, v in p.items() if k != "id"}, {
            "sources": 3, "channels": 2, "create": [{"name": "DOS", "number": 100, "sources": 2}], "delete": ["Viejo"],
            "manual": [{"channel": "Uno", "source": "XX: UNO"}]})
        self.assertEqual(p["id"], c.preview(c.classify(channels, streams, GROUPS, rules, state, regroup=True), channels, {})["id"])
        self.assertNotEqual(p["id"], c.preview(c.classify(channels, streams[:3], GROUPS, rules, state, regroup=True), channels, {})["id"])
        self.assertEqual(c.classify(channels, streams, GROUPS, rules, state)["undone"], [])  # de noche, no

    def test_no_toca_canales_fuera_de_ambito_automaticos_ni_ignorados(self):
        streams = [s(1, "XX: UNO", group=30), s(2, "XX: UNO", account=2), s(3, "XX: DOS"), s(4, "XX: DOS", account=2),
                   s(5, "XX: TRES"), s(6, "XX: TRES", account=2)]
        channels = [ch(1, "Uno", [1]), ch(2, "Dos", [3], auto_created=True), ch(3, "Tres", [5], number=150)]
        rules = c.load_rules('grupos = "^XX"\nexcluir = "PPV"\ncrear = true\nignorar = ["100-199"]\n')
        plan = c.classify(channels, streams, GROUPS, rules, {})
        self.assertEqual(plan["members"], {})
        self.assertEqual(plan["create"], [])  # sus claves son de otros canales: no se duplican

    def test_crea_por_clave_con_numero_grupo_epg_e_icono(self):
        streams = [s(1, "XX: CANAL NUEVO HD", tvg_id="nuevo.xx", logo_url="http://i/a.png"),
                   s(2, "XX: CANAL NUEVO", account=2, tvg_id="nuevo.xx", logo_url="http://i/a.png"),
                   s(3, "XX: OTRO", group=11)]
        rules = c.load_rules('grupos = "^XX"\ncrear = true\n')
        plan = c.classify([ch(1, "Viejo", [], number=40)], streams, GROUPS, rules, {})
        self.assertEqual([(x["name"], x["number"], x["group"], x["streams"], x["epg"], x["icon"]) for x in plan["create"]], [
            ("CANAL NUEVO", 41, "NACIONALES", [1, 2], "nuevo.xx", "http://i/a.png"),
            ("OTRO", 42, "DEPORTES", [3], None, None)])

    def test_los_nuevos_no_caen_en_numeros_ignorados(self):
        rules = c.load_rules('grupos = "^XX"\ncrear = true\nprimer_numero = 99\nignorar = ["100-199"]\n')
        plan = c.classify([ch(1, "Uno", [], number=99)], [s(1, "XX: NUEVO")], GROUPS, rules, {})
        self.assertEqual([x["number"] for x in plan["create"]], [200])

    def test_configuracion_no_duplica_un_canal_automatico(self):
        rules = c.load_rules('grupos = "^XX"\n[[canal]]\nnombre = "Uno"\ncoincide = "UNO"\nnumero = 150\n')
        plan = c.classify([ch(1, "Uno", [], auto_created=True)], [s(1, "XX: UNO")], GROUPS, rules, {})
        self.assertEqual((plan["create"], plan["members"]), ([], {}))
        self.assertEqual(c.fixed_changes([ch(1, "Uno", [])], c.load_rules('ignorar = ["100-199"]\n[[canal]]\nnombre = "Uno"\nnumero = 150\n')), {})

    def test_configuracion_va_al_completado_aunque_haya_otro_del_mismo_nombre(self):
        rules = c.load_rules('grupos = "^XX"\n[[canal]]\nnombre = "Uno"\ncoincide = "UNO"\n')
        channels = [ch(1, "Uno", [1]), ch(2, "Uno", [], auto_created=True)]
        plan = c.classify(channels, [s(1, "XX: UNO"), s(2, "XX: UNO", account=2)], GROUPS, rules, {})
        self.assertEqual(plan["members"], {1: [1, 2]})

    def test_configuracion_fuerza_canal_y_numero(self):
        streams = [s(1, "XX: CANAL UNO"), s(2, "XX: EL UNO", account=2)]
        rules = c.load_rules('grupos = "^XX"\n[[canal]]\nnombre = "Uno"\ncoincide = "CANALUNO|ELUNO"\nnumero = 7\n'
                             'grupo = "Generalistas"\n')
        plan = c.classify([], streams, GROUPS, rules, {})
        self.assertEqual([(x["name"], x["number"], x["group"], x["streams"]) for x in plan["create"]],
                         [("Uno", 7, "Generalistas", [1, 2])])

    def test_borra_solo_los_propios_vacios(self):
        channels = [ch(1, "Mío", []), ch(2, "A mano", []), ch(3, "Mío de otro Dispatcharr", [])]
        state = {"1": {"uuid": "uuid-1", "propio": True}, "3": {"uuid": "otro", "propio": True}}
        plan = c.classify(channels, [], GROUPS, c.Rules(), state)
        self.assertEqual(plan["delete"], [1])

    def test_clave_de_dos_canales_no_va_a_ninguno(self):
        streams = [s(1, "XX: UNO"), s(2, "XX: UNO", account=2), s(3, "XX: UNO", account=3)]
        plan = c.classify([ch(1, "Uno", [1]), ch(2, "Uno bis", [2])], streams, GROUPS, RULES, {})
        self.assertEqual(plan["ambiguous"], ["UNO"])
        self.assertEqual(plan["members"], {})

    def test_cambios_fijados_en_canales_que_existen(self):
        rules = c.load_rules('[[canal]]\nnombre = "Uno"\nnumero = 2\nicono = "http://i/u.png"\n'
                             '[[canal]]\nnombre = "Dos"\nnumero = 3\n')
        out = c.fixed_changes([ch(1, "Uno", []), ch(2, "Dos", [], number=5), ch(3, "Tres", [])], rules)
        self.assertEqual(out, {1: {"number": 2, "icon": "http://i/u.png"}})  # el 3 está ocupado


class Epg(unittest.TestCase):
    def test_exacto_y_luego_sin_mayusculas(self):
        index = c.epg_index([{"id": 1, "tvg_id": "Uno.xx"}, {"id": 2, "tvg_id": "uno.xx"}, {"id": 3, "tvg_id": "Dos.xx"}])
        self.assertEqual(c.find_epg("Uno.xx", index)["id"], 1)
        self.assertEqual(c.find_epg("UNO.XX", index)["id"], 2)
        self.assertEqual(c.find_epg("dos.xx", index)["id"], 3)
        self.assertIsNone(c.find_epg(None, index))


if __name__ == "__main__":
    unittest.main()

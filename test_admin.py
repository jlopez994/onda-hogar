"""Selftest de admin.py: el PIN, de dónde sale, el bloqueo y los permisos.

python test_admin.py        (o pytest test_admin.py)
"""
import json
import os
import pathlib
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parent))
import admin as a  # noqa: E402

a.ITERATIONS = 1000  # los tests no necesitan el coste de verdad


class Pin(unittest.TestCase):
    def test_hash_con_sal_y_comparacion(self):
        h = a.hash_pin("123456")
        self.assertNotIn("123456", h)
        self.assertNotEqual(h, a.hash_pin("123456"))
        self.assertTrue(a.check_pin("123456", h) and not a.check_pin("123457", h))
        self.assertFalse(a.check_pin("123456", "roto"))

    def test_formato(self):
        self.assertTrue(a.valid_pin("123456") and a.valid_pin("1" * 32))
        for bad in ("12345", "1" * 33, "12345a", "١٢٣٤٥٦", 123456, None):
            self.assertFalse(a.valid_pin(bad), bad)

    def test_de_donde_sale(self):
        gen, pin = a.resolve(None, "")
        self.assertEqual((gen["origen"], len(pin)), ("generado", 8))
        self.assertTrue(a.check_pin(pin, gen["pin"]))
        env, none = a.resolve(gen, "111111")  # ADMIN_PIN nuevo manda sobre lo generado
        self.assertIsNone(none)
        self.assertTrue(a.check_pin("111111", env["pin"]))
        app = {**env, "pin": a.hash_pin("222222"), "origen": "app"}
        self.assertIs(a.resolve(app, "111111")[0], app)  # la misma variable: manda el cambiado en la app
        self.assertTrue(a.check_pin("333333", a.resolve(app, "333333")[0]["pin"]))  # otra: recupera
        self.assertIs(a.resolve(app, "")[0], app)

    def test_en_disco_solo_el_hash_y_privado(self):
        folder = tempfile.mkdtemp()
        with self.assertLogs("onda-home", "WARNING") as logs:
            adm = a.Admin(folder)
        pin = logs.records[0].args[0]
        path = os.path.join(folder, a.FILE)
        self.assertNotIn(pin, open(path).read())
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertTrue(adm.check(pin))
        with self.assertNoLogs("onda-home", "WARNING"):  # una sola vez
            self.assertTrue(a.Admin(folder).check(pin))
        adm.change("987654")
        self.assertTrue(a.Admin(folder).check("987654"))
        self.assertEqual(json.load(open(path))["origen"], "app")
        os.remove(path)  # recuperarlo: borrar su fichero
        self.assertTrue(a.Admin(folder, "555555").check("555555"))


class Casa(unittest.TestCase):
    def test_casa_o_vpn(self):
        for ip in ("10.1.2.3", "172.20.0.5", "192.168.1.9", "100.64.0.1", "127.0.0.1", "::1", "fd00::1", "::ffff:192.168.1.2"):
            self.assertTrue(a.home(ip), ip)
        for ip in ("8.8.8.8", "100.128.0.1", "2001:db8::1", "::ffff:8.8.8.8", "no-es-ip", ""):
            self.assertFalse(a.home(ip), ip)


class Bloqueo(unittest.TestCase):
    def setUp(self):
        self.t = [1000.0]
        self.lock = a.Lockout(lambda: self.t[0])

    def fail(self, keys=("ip:1",)):
        self.assertEqual(self.lock.attempt(keys), 0)
        self.lock.done(keys, False)

    def test_cinco_fallos_quince_minutos(self):
        for _ in range(5):
            self.fail()
        self.assertEqual(self.lock.attempt(("ip:1",)), a.BLOCK)
        self.assertEqual(self.lock.attempt(("ip:1", "aparato:otro")), a.BLOCK)  # basta con una clave
        self.assertEqual(self.lock.attempt(("ip:2",)), 0)
        self.t[0] += a.BLOCK - 1
        self.assertEqual(self.lock.attempt(("ip:1",)), 1)
        self.t[0] += 1
        self.assertEqual(self.lock.attempt(("ip:1",)), 0)

    def test_en_paralelo_no_pasan_mas_de_cinco(self):
        keys = ("ip:1",)
        self.assertEqual([self.lock.attempt(keys) for _ in range(6)], [0] * 5 + [a.BLOCK])

    def test_acertar_pone_a_cero_y_los_viejos_caducan(self):
        for _ in range(4):
            self.fail()
        self.lock.attempt(("ip:1",))
        self.lock.done(("ip:1",), True)
        for _ in range(4):
            self.fail()
        self.t[0] += a.BLOCK
        for _ in range(4):
            self.fail()
        self.assertEqual(self.lock.attempt(("ip:1",)), 0)


class Permisos(unittest.TestCase):
    def test_de_un_usuario_y_aparato_y_caducan(self):
        t = [0.0]
        tokens = a.Tokens(lambda: t[0])
        tok = tokens.issue("bob", "Pixel")
        self.assertTrue(tokens.valid(tok, "bob", "Pixel"))
        self.assertFalse(tokens.valid(tok, "bob", "Otro") or tokens.valid(tok, "alice", "Pixel") or tokens.valid(None, "bob", "Pixel"))
        t[0] = a.TOKEN_TTL
        self.assertFalse(tokens.valid(tok, "bob", "Pixel"))
        tok = tokens.issue("bob", "Pixel")
        tokens.revoke_all()
        self.assertFalse(tokens.valid(tok, "bob", "Pixel"))

    def test_tope_de_permisos(self):
        tokens = a.Tokens()
        first = tokens.issue("u", "d")
        for _ in range(a.MAX_TOKENS):
            tokens.issue("u", "d")
        self.assertFalse(tokens.valid(first, "u", "d"))


if __name__ == "__main__":
    unittest.main()

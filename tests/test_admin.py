"""Selftest de admin.py: quién es admin, casa o VPN y los permisos.

python tests/test_admin.py        (o pytest tests/test_admin.py)
"""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.comun import admin as a  # noqa: E402


class Admin(unittest.TestCase):
    def test_solo_el_nivel_de_admin_de_dispatcharr(self):
        self.assertTrue(a.is_admin({"user_level": 10}) and a.is_admin({"user_level": 11}))
        for user in ({"user_level": 1}, {"user_level": "10"}, {"user_level": True}, {}):
            self.assertFalse(a.is_admin(user), user)


class Casa(unittest.TestCase):
    def test_casa_o_vpn(self):
        for ip in ("10.1.2.3", "172.20.0.5", "192.168.1.9", "100.64.0.1", "127.0.0.1", "::1", "fd00::1", "::ffff:192.168.1.2"):
            self.assertTrue(a.home(ip), ip)
        for ip in ("8.8.8.8", "100.128.0.1", "2001:db8::1", "::ffff:8.8.8.8", "no-es-ip", ""):
            self.assertFalse(a.home(ip), ip)


class Permisos(unittest.TestCase):
    def test_de_un_usuario_y_aparato_y_caducan(self):
        t = [0.0]
        tokens = a.Tokens(lambda: t[0])
        tok = tokens.issue("bob", "Pixel")
        self.assertTrue(tokens.valid(tok, "bob", "Pixel"))
        self.assertFalse(tokens.valid(tok, "bob", "Otro") or tokens.valid(tok, "alice", "Pixel") or tokens.valid(None, "bob", "Pixel"))
        t[0] = a.TOKEN_TTL
        self.assertFalse(tokens.valid(tok, "bob", "Pixel"))

    def test_tope_de_permisos(self):
        tokens = a.Tokens()
        first = tokens.issue("u", "d")
        for _ in range(a.MAX_TOKENS):
            tokens.issue("u", "d")
        self.assertFalse(tokens.valid(first, "u", "d"))


if __name__ == "__main__":
    unittest.main()

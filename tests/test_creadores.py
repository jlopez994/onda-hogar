"""Selftest de creadores.py: quién programó cada grabación, en disco.

python tests/test_creadores.py
"""
import json
import os
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.video import creadores as c  # noqa: E402


class CreadoresTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, c.FILE)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_ida_y_vuelta_y_olvido(self) -> None:
        cr = c.Creators(self.path)
        cr.add(5, "alice")
        cr.add(6, "bob")
        cr.add(7, "alice")
        self.assertEqual((cr.of(5), cr.of(6), cr.of(8), cr.of("5"), cr.of(True)), ("alice", "bob", None, None, None))
        cr.drop(6)
        cr.keep([5, 9])
        self.assertEqual(json.loads(pathlib.Path(self.path).read_text()), {"5": "alice"})
        self.assertEqual(c.Creators(self.path).of(5), "alice")

    def test_un_fichero_roto_o_raro_empieza_sin_creadores(self) -> None:
        for raw in ("{roto", "[1, 2]", '{"x": "alice", "3": 4, "٣": "bob", "2": "carol"}'):
            with self.subTest(raw=raw):
                pathlib.Path(self.path).write_text(raw)
                with self.assertLogs("onda-home", "ERROR") if raw == "{roto" else _nada():
                    cr = c.Creators(self.path)
                self.assertEqual([cr.of(i) for i in (2, 3)], ["carol" if raw.startswith('{"x"') else None, None])

    def test_sin_disco_sigue_en_memoria_y_avisa(self) -> None:
        cr = c.Creators(os.path.join(self.tmp.name, "no-existe", c.FILE))
        with self.assertLogs("onda-home", "ERROR"):
            cr.add(5, "alice")
        self.assertEqual(cr.of(5), "alice")


class _nada:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None


if __name__ == "__main__":
    unittest.main(verbosity=2)

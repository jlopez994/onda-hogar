"""Los audios de un HLS por separado: con trozos hechos a mano y, si hay ffmpeg, con los suyos.

python tests/test_pistas.py
"""
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).parents[1]))
from onda.video import pistas  # noqa: E402

VIDEO, PMT = 0x100, 0x1000
LIST = b"#EXTM3U\n#EXTINF:2.0,\n6.ts\n#EXT-X-DISCONTINUITY\n#EXTINF:2.0,\n7.ts\n"


def packet(pid: int, payload: bytes, clock: bytes = b"", start: bool = True) -> bytes:
    size = pistas.PACKET - 4
    head = bytes((0x47, (0x40 if start else 0) | pid >> 8, pid & 0xFF, 0x30 if clock or len(payload) < size else 0x10))
    if clock or len(payload) < size:
        field = (b"\x10" + clock) if clock else b"\0"
        room = size - 1 - len(payload)
        return head + bytes((room,)) + (field.ljust(room, b"\xff") if room else b"") + payload
    return head + payload


def table(section: bytes) -> bytes:
    return b"\0" + section + pistas._crc(section)


def audio(i: int, language: str = "", kind: int = 0x0F, extra: bytes = b"") -> bytes:
    info = extra + (b"\x0a\x04" + language.encode() + b"\0" if language else b"")
    return bytes((kind, 0xE1, i + 1)) + (0xF000 | len(info)).to_bytes(2, "big") + info


def segment(*audios: bytes) -> bytes:
    """Un trozo con vídeo (que lleva el reloj) y esos audios, dos paquetes de cada."""
    pat = b"\0\xb0\x0d\0\x01\xc1\0\0\0\x01" + (0xE000 | PMT).to_bytes(2, "big")
    body = b"\0\x01\xc1\0\0" + (0xE000 | VIDEO).to_bytes(2, "big") + b"\xf0\0" + bytes((0x1B, 0xE1, 0, 0xF0, 0)) + b"".join(audios)
    pmt = table(b"\x02" + (0xB000 | len(body) + 4).to_bytes(2, "big") + body)
    # Como ffmpeg cuando no cabe en un paquete: sigue en los que hagan falta.
    tables = [packet(PMT, pmt[i:i + 184], start=i == 0) for i in range(0, len(pmt), 184)]
    data = [packet(VIDEO, b"V" * 100, clock=bytes(range(1, 7))), packet(VIDEO, b"v" * 184, start=False)]
    data += [packet(VIDEO + 1 + i, bytes((65 + i,)) * 184) for i in range(len(audios))] * 2
    return b"".join([packet(0, table(pat)), *tables, *data])


def pids(ts: bytes) -> list[int]:
    return [pistas._pid(ts[i:]) for i in range(0, len(ts), pistas.PACKET)]


class PistasTest(unittest.TestCase):
    def test_los_audios_en_su_orden_y_con_su_idioma(self) -> None:
        ac3 = audio(1, "eng", 0x06, b"\x6a\x01\0")
        subtitles = audio(2, "spa", 0x06, b"\x59\x00")
        ts = segment(audio(0, "spa"), ac3, subtitles, audio(3, "und"), audio(4))
        self.assertEqual([(a.pid, a.language) for a in pistas.audios(ts)], [(0x101, "spa"), (0x102, "eng"), (0x104, ""), (0x105, "")])

    def test_una_pmt_de_varios_paquetes(self) -> None:
        ts = segment(*(audio(i, "spa", 0x81, b"\x05\x04AC-3") for i in range(12)))
        self.assertEqual(len(pistas.audios(ts)), 12)
        self.assertEqual([a.pid for a in pistas.audios(pistas.only(ts, 11))], [0x10C])

    def test_un_audio_suelto_lleva_sus_paquetes_y_el_reloj(self) -> None:
        ts = segment(audio(0, "spa"), audio(1, "eng"))
        out = pistas.only(ts, 1)
        self.assertEqual(pids(out), [0, PMT, VIDEO, 0x102, 0x102])
        self.assertEqual([(a.pid, a.language) for a in pistas.audios(out)], [(0x102, "eng")])
        clock = out[2 * 188:3 * 188]
        self.assertEqual((clock[3], clock[4], clock[5], clock[6:12], clock[12:]), (0x20, 183, 0x10, bytes(range(1, 7)), b"\xff" * 176))
        self.assertEqual(out[3 * 188:4 * 188], packet(0x102, b"B" * 184))

    def test_el_primero_va_con_su_video_y_sin_los_demas(self) -> None:
        out = pistas.only(segment(audio(0, "spa"), audio(1, "eng")), 0)
        self.assertEqual(pids(out), [0, PMT, VIDEO, VIDEO, 0x101, 0x101])
        self.assertEqual([e[0] for e in pistas._entries(pistas._program(out)[1])], [0x1B, 0x0F])

    def test_un_trozo_sin_ese_audio_va_con_el_primero(self) -> None:
        self.assertEqual(pids(pistas.only(segment(audio(0, "spa")), 3)), [0, PMT, VIDEO, 0x101, 0x101])

    def test_sin_audios_o_sin_ser_ts(self) -> None:
        mute = segment()
        self.assertEqual((pistas.only(mute, 0), pistas.only(mute, 1)), (mute, None))
        for raw in (b"", b"G" * 188 * 3, b"T" * 1000, b"\x47" * 188, segment(audio(0))[:-1]):
            self.assertEqual((pistas.audios(raw), pistas.only(raw, 0)), ([], None))

    def test_lista_de_un_audio(self) -> None:
        self.assertEqual(pistas.playlist(LIST, 1), LIST.replace(b".ts", b".ts?audio=1"))

    def test_lista_maestra(self) -> None:
        asked = []

        def load(name: str) -> bytes:
            asked.append(name)
            return segment(audio(0, "spa"), audio(1, "qaa"), audio(2, "spa"), audio(3), audio(4, "jpn"))
        self.assertEqual(pistas.master(LIST, load).decode(), """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Español",LANGUAGE="es",DEFAULT=YES,AUTOSELECT=YES
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Versión original",LANGUAGE="qaa",DEFAULT=NO,AUTOSELECT=YES,URI="index.m3u8?audio=1"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Español 3",LANGUAGE="es",DEFAULT=NO,AUTOSELECT=YES,URI="index.m3u8?audio=2"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Audio 4",DEFAULT=NO,AUTOSELECT=YES,URI="index.m3u8?audio=3"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="jpn",LANGUAGE="jpn",DEFAULT=NO,AUTOSELECT=YES,URI="index.m3u8?audio=4"
#EXT-X-STREAM-INF:BANDWIDTH=8000000,AUDIO="audio"
index.m3u8?audio=0
""")
        self.assertEqual(asked, ["7.ts"])

    def test_con_un_audio_no_hay_lista_maestra(self) -> None:
        for data, ts in ((LIST, segment(audio(0, "spa"))), (LIST, None), (b"#EXTM3U\n", b"")):
            self.assertEqual(pistas.master(data, lambda name: ts), b"")


@unittest.skipUnless(shutil.which("ffmpeg"), "sin ffmpeg")
class ConFfmpegTest(unittest.TestCase):
    def ffmpeg(self, *args: str) -> bytes:
        return subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", *args], check=True, capture_output=True).stdout

    def test_cada_audio_sale_igual_que_entro(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.ffmpeg(
                "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25", "-f", "lavfi", "-i", "sine=440", "-f", "lavfi", "-i", "sine=1200", "-t", "6",
                "-map", "0", "-map", "1", "-map", "2", "-c:v", "libx264", "-preset", "ultrafast", "-g", "50", "-c:a:0", "aac", "-c:a:1", "mp2",
                "-metadata:s:a:0", "language=spa", "-metadata:s:a:1", "language=eng",
                "-f", "hls", "-hls_time", "2", "-hls_list_size", "0", "-hls_segment_filename", f"{tmp}/%d.ts", f"{tmp}/index.m3u8")
            ts = pathlib.Path(tmp, "1.ts").read_bytes()
            self.assertEqual([a.language for a in pistas.audios(ts)], ["spa", "eng"])
            for track in (0, 1):
                alone = pathlib.Path(tmp, f"solo{track}.ts")
                alone.write_bytes(pistas.only(ts, track))
                # framecrc lleva los tiempos y la suma de cada paquete: ni un bit ni una marca de tiempo distintos.
                crc = [self.ffmpeg("-copyts", "-i", str(f), "-map", f"0:a:{n}", "-c", "copy", "-f", "framecrc", "-")
                       for f, n in ((pathlib.Path(tmp, "1.ts"), track), (alone, 0))]
                self.assertEqual(crc[0], crc[1])
                self.assertGreater(crc[0].count(b"\n"), 40)


if __name__ == "__main__":
    unittest.main(verbosity=2)

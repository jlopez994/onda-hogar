"""Lo que se lee de los trozos de un HLS: sus audios por separado (la lista maestra y cada audio) y sus fotogramas clave.

Los trozos llevan todos los audios mezclados y un reproductor solo saca uno. Aquí no se graba ni se recodifica nada:
al servir un trozo se dejan solo los paquetes del audio pedido, con sus marcas de tiempo, así que los trozos, los saltos y
la ventana son los mismos que los del vídeo.

shortcut: espera los trozos que escribe ffmpeg (paquetes de 188 bytes, un programa); con otros no hay audios que elegir.
"""
import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass

PACKET = 188
# HLS lo exige; con una sola calidad, ningún reproductor decide nada con él.
BANDWIDTH = 8_000_000
NAMES = {
    "spa": ("es", "Español"), "cat": ("ca", "Català"), "eus": ("eu", "Euskara"), "baq": ("eu", "Euskara"), "glg": ("gl", "Galego"),
    "eng": ("en", "English"), "fra": ("fr", "Français"), "fre": ("fr", "Français"), "deu": ("de", "Deutsch"), "ger": ("de", "Deutsch"),
    "ita": ("it", "Italiano"), "por": ("pt", "Português"), "qaa": ("qaa", "Versión original"),
}
VIDEO_TYPES = frozenset((0x01, 0x02, 0x10, 0x1B, 0x24))
AUDIO_TYPES = frozenset((0x03, 0x04, 0x0F, 0x11, 0x81, 0x82, 0x87))
# En un tipo privado (0x06) el códec va en un descriptor: AC-3, E-AC-3, DTS y AAC de DVB, o el de registro.
DVB_AUDIO = frozenset((0x6A, 0x7A, 0x7B, 0x7C))
REGISTERED_AUDIO = frozenset((b"AC-3", b"EAC3", b"Opus"))


@dataclass(frozen=True)
class Audio:
    pid: int
    entry: bytes  # su entrada en la PMT
    language: str  # ISO 639-2, o "" si no se sabe


def _pid(packet: bytes) -> int:
    """El de un paquete o el de una entrada de la PMT: están en los mismos bytes."""
    return (packet[1] & 0x1F) << 8 | packet[2]


def _section(ts: bytes, pid: int) -> bytes:
    """La primera tabla entera de ese PID, quizá en varios paquetes; b"" si no está."""
    data = b""
    for i in range(0, len(ts), PACKET):
        p = ts[i:i + PACKET]
        if _pid(p) != pid or not p[3] & 0x10:
            continue
        payload = p[5 + p[4]:] if p[3] & 0x20 else p[4:]
        if p[1] & 0x40:
            data = payload[1 + payload[0]:] if payload else b""
        elif data:
            data += payload
        if len(data) >= 3 and len(data) >= (end := 3 + ((data[1] & 0x0F) << 8 | data[2])):
            return data[:end]
    return b""


def _descriptors(data: bytes) -> dict[int, bytes]:
    out, i = {}, 0
    while i + 2 <= len(data):
        out.setdefault(data[i], data[i + 2:i + 2 + data[i + 1]])
        i += 2 + data[i + 1]
    return out


def _program(ts: bytes) -> tuple[int, bytes]:
    """(PID de la PMT, la PMT); la PMT es b"" si esto no es un TS de los de ffmpeg."""
    if not ts or len(ts) % PACKET or ts[::PACKET].strip(b"\x47"):
        return 0, b""
    pat = _section(ts, 0)
    if len(pat) < 16:
        return 0, b""
    pid = (pat[10] & 0x1F) << 8 | pat[11]
    pmt = _section(ts, pid)
    return pid, pmt if len(pmt) >= 16 else b""


def _entries(pmt: bytes) -> list[bytes]:
    out = []
    i = 12 + ((pmt[10] & 0x0F) << 8 | pmt[11]) if pmt else 0
    while i + 5 <= len(pmt) - 4:
        size = 5 + ((pmt[i + 3] & 0x0F) << 8 | pmt[i + 4])
        out.append(pmt[i:i + size])
        i += size
    return out


def _audios(entries: list[bytes]) -> list[Audio]:
    out = []
    for entry in entries:
        found = _descriptors(entry[5:])
        private = entry[0] == 0x06 and (DVB_AUDIO & found.keys() or found.get(0x05, b"")[:4] in REGISTERED_AUDIO)
        if entry[0] in AUDIO_TYPES or private:
            code = found.get(0x0A, b"")[:3].decode("latin-1").lower()
            known = re.fullmatch(r"[a-z]{3}", code) and code not in ("und", "mul", "mis", "zxx")
            out.append(Audio(_pid(entry), entry, code if known else ""))
    return out


def audios(ts: bytes) -> list[Audio]:
    """Los audios que declara un trozo, en su orden: el primero es el que suena sin elegir."""
    return _audios(_entries(_program(ts)[1]))


def keyframes(ts: bytes) -> tuple[bytes, ...]:
    """La huella de cada fotograma clave del vídeo, sin sus marcas de tiempo: la misma imagen enviada dos veces la repite."""
    video = next((_pid(e) for e in _entries(_program(ts)[1]) if e[0] in VIDEO_TYPES), None)
    if video is None:
        return ()
    out: list[bytes] = []
    frame = None
    for i in range(0, len(ts), PACKET):
        if (ts[i + 1] & 0x1F) << 8 | ts[i + 2] != video:
            continue
        flags = ts[i + 3]
        at = i + 5 + ts[i + 4] if flags & 0x20 else i + 4
        if ts[i + 1] & 0x40:  # empieza un fotograma
            if frame:
                out.append(frame.digest())
            key = flags & 0x20 and ts[i + 4] and ts[i + 5] & 0x40
            start = at + 9 + ts[at + 8] if at + 8 < i + PACKET else i + PACKET
            # Sin la cabecera entera en el paquete, sus marcas de tiempo entrarían en la huella.
            frame = hashlib.md5(usedforsecurity=False) if key and start < i + PACKET else None
            at = start
        if frame and flags & 0x10:
            frame.update(ts[at:i + PACKET])
    if frame:
        out.append(frame.digest())
    return tuple(out)


def _crc(data: bytes) -> bytes:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = (crc << 1 ^ (0x04C11DB7 if crc & 0x80000000 else 0)) & 0xFFFFFFFF
    return crc.to_bytes(4, "big")


def _packet_of(section: bytes) -> bytes:
    """El paquete de una tabla, sin sus 4 bytes de cabecera."""
    return (b"\0" + section + _crc(section)).ljust(PACKET - 4, b"\xff")


def only(ts: bytes, track: int) -> bytes | None:
    """El trozo con un solo audio: el 0 con su vídeo y los demás solos. None si no lo hay o esto no es un TS.

    Un trozo que no trae ese audio (el canal cambió de origen) va con el primero. El 0 no sirve con todos mezclados:
    Media3 no saca el primero, sino el del tipo de flujo más bajo."""
    pmt_pid, pmt = _program(ts)
    entries = _entries(pmt)
    found = _audios(entries)
    if not found:
        return ts if pmt and track == 0 else None
    audio = found[track] if track < len(found) else found[0]
    others = {a.pid for a in found if a is not audio}
    rest = [e for e in entries if _pid(e) not in others] if track == 0 else [audio.entry]
    body = pmt[3:10] + b"\xf0\x00" + b"".join(rest)
    table = _packet_of(pmt[:1] + (0xB000 | len(body) + 4).to_bytes(2, "big") + body)
    if len(table) > PACKET - 4:
        return None
    clock = _pid(pmt[7:10])  # el reloj (PCR) suele ir en los paquetes del vídeo: sin él, de esos solo queda el reloj
    out = []
    for i, (high, low) in enumerate(zip(ts[1::PACKET], ts[2::PACKET])):
        pid, at = (high & 0x1F) << 8 | low, i * PACKET
        if pid == pmt_pid:
            if high & 0x40:
                out.append(bytes((0x47, high, low, 0x10 | ts[at + 3] & 0x0F)) + table)
        elif pid in (0, audio.pid) or (track == 0 and pid not in others):
            out.append(ts[at:at + PACKET])
        elif pid == clock and ts[at + 3] & 0x20 and ts[at + 4] >= 7 and ts[at + 5] & 0x10:
            out.append((bytes((0x47, high & 0x1F, low, 0x20, PACKET - 5, ts[at + 5] & 0x80 | 0x10)) + ts[at + 6:at + 12]).ljust(PACKET, b"\xff"))
    return b"".join(out)


def playlist(data: bytes, track: int) -> bytes:
    """La lista de ese audio: la misma, con sus trozos."""
    return b"\n".join(b"%s?audio=%d" % (x, track) if x.strip() and not x.startswith(b"#") else x for x in data.split(b"\n"))


def _names(found: list[Audio]) -> list[str]:
    """Distintos entre sí, como pide HLS."""
    out: list[str] = []
    for i, a in enumerate(found, 1):
        base = NAMES[a.language][1] if a.language in NAMES else a.language or f"Audio {i}"
        out.append(f"{base} {i}" if base in out else base)
    return out


def master(data: bytes, load: Callable[[str], bytes | None]) -> bytes:
    """La lista maestra de una lista de trozos, o b"" si solo hay un audio. `load`: un trozo por su nombre."""
    last = next((x for x in reversed(data.splitlines()) if x.strip() and not x.startswith(b"#")), b"")
    found = audios(load(last.decode("ascii", "replace")) or b"") if last else []
    if len(found) < 2:
        return b""
    lines = ["#EXTM3U", "#EXT-X-VERSION:6"]
    for i, (a, name) in enumerate(zip(found, _names(found))):
        language = NAMES.get(a.language, (a.language,))[0]
        lines.append(
            f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="{name}",' + (f'LANGUAGE="{language}",' if language else "")
            + f"DEFAULT={'NO' if i else 'YES'},AUTOSELECT=YES"
            # El primero va sin dirección: está en los trozos del vídeo.
            + (f',URI="index.m3u8?audio={i}"' if i else ""))
    return "\n".join([*lines, f'#EXT-X-STREAM-INF:BANDWIDTH={BANDWIDTH},AUDIO="audio"', "index.m3u8?audio=0", ""]).encode()

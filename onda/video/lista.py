"""La lista del diferido que se sirve: la que escribe ffmpeg sin lo que el proveedor manda dos veces.

Tras un corte, el proveedor vuelve a empezar unos segundos atrás y manda de golpe lo que ya había mandado (medido: 24 s).
Publicado tal cual, la tele salta hacia atrás, lo repite y se queda ese rato más lejos del directo.

Un trozo se publica o no una sola vez: un reproductor no admite que la lista cambie por detrás.
"""
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

# A cuánto del final empieza un reproductor, en segundos. El proveedor manda a tandas y pasa varios segundos sin dar
# nada: más cerca, la imagen se para; más lejos, es retraso.
HOLD_BACK = 16.0
# Cuánto atrás se busca lo repetido, en trozos publicados.
LOOKBACK = 60
# Una repetición trae al menos estos fotogramas clave distintos ya vistos, en más de un trozo: una carta fija o un fondo negro se parecen a sí mismos.
REPEAT_MIN = 3
# Lo repetido llega de golpe. Sin otro trozo en este rato, es que el canal emite eso (una carta en bucle) y se publica.
REPEAT_WAIT = 1.0
DISCONTINUITY = b"#EXT-X-DISCONTINUITY"
SEQUENCE = b"#EXT-X-MEDIA-SEQUENCE:"
TARGET = b"#EXT-X-TARGETDURATION:"


@dataclass(frozen=True)
class Segment:
    name: str
    seconds: float
    tags: tuple[bytes, ...]  # sus líneas, sin la discontinuidad ni el nombre
    broken: bool  # con discontinuidad delante


@dataclass(frozen=True)
class Published:
    number: int
    breaks: int  # discontinuidades hasta él, con la suya
    broken: bool


def parse(raw: bytes) -> tuple[list[bytes], list[Segment]]:
    """(cabecera, trozos) de una lista de ffmpeg."""
    head: list[bytes] = []
    segments: list[Segment] = []
    tags: list[bytes] = []
    for line in filter(None, map(bytes.strip, raw.splitlines())):
        if not line.startswith(b"#"):
            seconds = next((float(t[8:].split(b",")[0]) for t in tags if t.startswith(b"#EXTINF:")), 0.0)
            segments.append(Segment(line.decode("ascii", "replace"), seconds, tuple(t for t in tags if t != DISCONTINUITY), DISCONTINUITY in tags))
            tags = []
        elif segments or tags or line == DISCONTINUITY or line.startswith(b"#EXTINF:"):
            tags.append(line)
        else:
            head.append(line)
    return head, segments


class Playlist:
    """La de una sesión. `keys`: los fotogramas clave de un trozo; `arrived`: cuándo acabó de escribirse."""

    def __init__(self, keys: Callable[[str], tuple[bytes, ...]], arrived: Callable[[str], float]) -> None:
        self._keys, self._arrived = keys, arrived
        self._waiting: dict[str, tuple[bytes, ...]] = {}  # las huellas de los que aún no se han decidido
        self._decided: dict[str, Published | None] = {}  # None: repetido, no se publica
        self._seen: deque[tuple[bytes, ...]] = deque(maxlen=LOOKBACK)
        self._last = Published(-1, 0, False)
        self._skipped = False

    def _publish(self, s: Segment, keys: tuple[bytes, ...]) -> None:
        # Lo que se salta deja un hueco en las marcas de tiempo: el reproductor tiene que saberlo.
        broken = s.broken or self._skipped
        self._skipped = False
        self._last = self._decided[s.name] = Published(self._last.number + 1, self._last.breaks + broken, broken)
        self._seen.append(keys)

    def _repeated(self, keys: tuple[bytes, ...]) -> bool:
        return any(k in seen for seen in self._seen for k in keys)

    def _decide(self, pending: list[Segment], now: float) -> None:
        keys = self._waiting = {s.name: self._waiting[s.name] if s.name in self._waiting else self._keys(s.name) for s in pending}
        while pending:
            if not self._repeated(keys[pending[0].name]):
                s = pending.pop(0)
                self._publish(s, keys[s.name])
                continue
            run = [pending[0]]
            for s in pending[1:]:
                if not self._repeated(keys[s.name]):
                    break
                run.append(s)
            first, last = self._arrived(run[0].name), self._arrived(run[-1].name)
            # Con uno solo aún no se sabe a qué ritmo llega.
            at_once = len(run) == 1 or last - first < sum(s.seconds for s in run[1:]) / 2
            if at_once and len(run) == len(pending) and now - last < REPEAT_WAIT:
                return  # puede que siga: se decide entero
            again = {k for s in run for k in keys[s.name] if self._repeated((k,))}
            if len(run) > 1 and len(again) >= REPEAT_MIN and at_once:
                self._decided.update({s.name: None for s in run})
                self._skipped = True
            else:
                for s in run:
                    self._publish(s, keys[s.name])
            del pending[:len(run)]

    def serve(self, raw: bytes, now: float) -> tuple[bytes, int]:
        """(la lista para el reproductor, cuántos trozos lleva). `now`, en el reloj de `arrived`."""
        head, segments = parse(raw)
        self._decide([s for s in segments if s.name not in self._decided], now)
        if segments:
            current = {s.name for s in segments}
            self._decided = {name: p for name, p in self._decided.items() if name in current}
        shown = [(s, p) for s in segments if (p := self._decided.get(s.name))]
        first = shown[0][1] if shown else Published(0, 0, False)
        target = max((int(line[len(TARGET):]) for line in head if line.startswith(TARGET)), default=0)
        out = [line for line in head if not line.startswith(SEQUENCE)]
        out += [b"#EXT-X-SERVER-CONTROL:HOLD-BACK=%.1f" % max(HOLD_BACK, 3 * target),  # HLS pide al menos 3 trozos
                SEQUENCE + b"%d" % first.number,
                b"#EXT-X-DISCONTINUITY-SEQUENCE:%d" % (first.breaks - first.broken)]
        for s, p in shown:
            out += [*([DISCONTINUITY] if p.broken else []), *s.tags, s.name.encode()]
        return b"\n".join([*out, b""]), len(shown)

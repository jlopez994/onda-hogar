"""Fiabilidad de cada origen medida en lo que se ve en casa, y el orden de failover que sale de ella.

Solo lógica: el organizador (organizador.py) lee el estado de Dispatcharr, llama aquí y escribe. Por origen (id de stream
de Dispatcharr) se guarda, sin nada de quién lo ve: segundos vistos (`s`), segundos por debajo de tiempo real o
parado (`lento`), cambios por fallo (`fallos`), arranques vistos (`arranques`) y los de más de SLOW_START s (`lentos`),
la última altura y fps medidos (`alto`, `fps`) y su nivel (`nivel`).
"""
from __future__ import annotations

import math
import re

# Los primeros segundos de un origen van a ráfaga para llenar el búfer: su velocidad no dice nada.
WARMUP = 20.0
# Menos de media hora vista no es un dato: con eso no se mueve nada.
MIN_SECONDS = 1800.0
# Un 10 % del tiempo por debajo de tiempo real pesa como un corte por hora.
SLOW_WEIGHT = 10.0
SLOW_START = 10.0
# Cada noche las medidas pierden un 10 %: lo de hace un mes apenas cuenta y un origen arreglado vuelve a subir.
DECAY = 0.9
GOOD, NEUTRAL, BAD = 0, 1, 2
# Histéresis: (entra, sale). Bueno por debajo de 1 fallo/h y no deja de serlo hasta 1,5; malo desde 3 y hasta bajar de 2.
GOOD_IN, GOOD_OUT, BAD_IN, BAD_OUT = 1.0, 1.5, 3.0, 2.0
PRE_ACTIVE = frozenset(("initializing", "connecting", "waiting_for_clients"))
COUNTERS = ("s", "lento", "fallos", "arranques", "lentos")


def _num(value: object) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _sid(value: object) -> int | None:
    return value if type(value) is int else int(value) if isinstance(value, str) and value.isdigit() else None


def height(stats: dict) -> int:
    m = re.search(r"x(\d+)", str(stats.get("resolution") or ""))
    return int(m[1]) if m else 0


def _bump(origins: dict, sid: int, **add: float) -> None:
    cur = origins.setdefault(str(sid), {})
    for k, v in add.items():
        cur[k] = round(cur.get(k, 0) + v, 1)


def observe(origins: dict, runs: dict, status: list, now: float, chosen: set, measured=lambda stats: stats,
            cap: float = 60.0) -> tuple[dict, dict, list[tuple[str, int]]]:
    """Una muestra de /proxy/ts/status. `runs` es lo visto en la anterior por canal (uuid); `chosen`, los (uuid, origen)
    pedidos a mano desde /source, que no cuentan como fallo. Devuelve (medidas, runs, [(uuid, origen al que se cambió)]).
    `cap`: un hueco mayor entre muestras (servicio parado) no se cuenta entero."""
    origins = {k: dict(v) for k, v in origins.items()}
    new_runs, switched = {}, []
    for ch in status:
        if not isinstance(ch, dict) or not isinstance(ch.get("channel_id"), str):
            continue
        uuid, sid, state = ch["channel_id"], _sid(ch.get("stream_id")), str(ch.get("state") or "")
        started = _num(ch.get("started_at"))
        if sid is None or started is None:
            continue
        prev = runs.get(uuid)
        same = prev is not None and prev["started"] == started
        run = {"started": started, "stream": sid, "since": now, "t": now, "state": state,
               "pre": state in PRE_ACTIVE, "counted": False}
        if same:
            run.update(since=prev["since"], pre=prev["pre"] or run["pre"], counted=prev["counted"])
            if prev["stream"] != sid:
                run.update(since=now, counted=True)  # el arranque de un origen tras un cambio no se ve
                if (uuid, sid) not in chosen:
                    _bump(origins, prev["stream"], fallos=1)
                switched.append((uuid, sid))
            elif state == "active" and prev["state"] in ("active", "buffering"):
                dt = min(now - prev["t"], cap)
                speed = _num(ch.get("ffmpeg_speed"))
                slow = prev["state"] == "buffering" or (now - prev["since"] > WARMUP and speed is not None and speed < 1)
                _bump(origins, sid, s=dt, lento=dt if slow else 0)
            elif state == "buffering":
                _bump(origins, sid, s=min(now - prev["t"], cap), lento=min(now - prev["t"], cap))
        if state == "error" and not (same and prev["state"] == "error"):
            _bump(origins, sid, fallos=1)
        if state == "active" and not run["counted"]:
            # Visto antes de estar activo: se sabe cuánto tardó. Visto ya activo y recién arrancado: tardó poco.
            took = now - started
            if run["pre"] or took <= SLOW_START:
                _bump(origins, sid, arranques=1, lentos=1 if took > SLOW_START else 0)
            run["counted"] = True
        stats = measured({k: ch.get(k) for k in ("resolution", "source_fps", "sample_rate", "video_codec")})
        if state == "active" and (h := height(stats)):
            origins.setdefault(str(sid), {}).update(alto=h, fps=_num(stats.get("source_fps")) or 0)
        new_runs[uuid] = run
    return origins, new_runs, switched


def rate(o: dict) -> float | None:
    """Fallos por hora vista, con los arranques lentos a medias y el tiempo lento convertido; None si hay poco dato."""
    s = o.get("s", 0)
    if s < MIN_SECONDS:
        return None
    return (o.get("fallos", 0) + 0.5 * o.get("lentos", 0)) / (s / 3600) + SLOW_WEIGHT * o.get("lento", 0) / s


def level(o: dict) -> int:
    r, prev = rate(o), o.get("nivel", NEUTRAL)
    if r is None:
        return NEUTRAL
    if r < (GOOD_OUT if prev == GOOD else GOOD_IN):
        return GOOD
    if r >= (BAD_OUT if prev == BAD else BAD_IN):
        return BAD
    return NEUTRAL


def nightly(origins: dict, alive: set[int], decay: bool = True) -> dict:
    """Las medidas de la noche: nivel nuevo, contadores rebajados (con `decay`) y fuera los orígenes que ya no existen."""
    out = {}
    for k, o in origins.items():
        if not k.isdigit() or int(k) not in alive:
            continue
        o = {**o, "nivel": level(o)}
        out[k] = {**o, **{c: round(o[c] * (DECAY if decay else 1), 1) for c in COUNTERS if c in o}}
    return out


def _quality(stats: dict) -> tuple[int, int, int] | None:
    """Solo lo medido por Dispatcharr (el nombre engaña): altura, códec y fps; None sin medir."""
    h = height(stats)
    if not h:
        return None
    hevc = str(stats.get("video_codec") or "").lower() in ("hevc", "h265")
    return -(3 if h >= 2000 else 2 if h >= 1000 else 1 if h >= 700 else 0), int(hevc), -int((_num(stats.get("source_fps")) or 0) >= 48)


def interleave(items: list, account) -> list:
    """Alterna proveedores sin mover el primero: si uno falla, el siguiente no choca con la conexión que aún se cuenta."""
    queues: dict = {}
    for x in items:
        queues.setdefault(account(x), []).append(x)
    out = []
    while queues:
        for acc in list(queues):
            out.append(queues[acc].pop(0))
            if not queues[acc]:
                del queues[acc]
    return out


def _runs(items: list, key) -> list[list]:
    out: list[list] = []
    for x in items:
        if out and key(out[-1][0]) == key(x):
            out[-1].append(x)
        else:
            out.append([x])
    return out


def order(streams: list[dict], origins: dict, favorite: int | None = None, measured=lambda stats: stats) -> list[int]:
    """Orden de failover del canal: el favorito, luego por nivel de fiabilidad y luego por calidad medida, alternando
    proveedores a igualdad. Sin datos no se mueve nada: el orden es estable y, dentro de un nivel, solo se reordenan
    entre sí los huecos de los orígenes medidos. Los caducados van detrás y los streams propios (la carta de «no
    disponible»), al final."""
    def quality(x: dict):
        return _quality(measured(x.get("stream_stats") if isinstance(x.get("stream_stats"), dict) else {}))

    def rank(x: dict) -> tuple:
        return x["id"] != favorite, bool(x.get("is_stale")), origins.get(str(x["id"]), {}).get("nivel", NEUTRAL)
    out = []
    for run in _runs(sorted((x for x in streams if not x.get("is_custom")), key=rank), rank):
        slots = [i for i, x in enumerate(run) if quality(x) is not None]
        known = sorted((run[i] for i in slots), key=quality)
        known = [y for same in _runs(known, quality) for y in interleave(same, lambda x: x.get("m3u_account"))]
        for i, x in zip(slots, known):
            run[i] = x
        out += run
    return [x["id"] for x in out] + [x["id"] for x in streams if x.get("is_custom")]


def promoted(streams: list[int], sid: int) -> list[int] | None:
    """El orden con `sid` primero; None si ya lo está o no es del canal."""
    if sid not in streams or streams[0] == sid:
        return None
    return [sid] + [x for x in streams if x != sid]

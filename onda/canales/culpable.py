"""Por qué se cortó un canal: cruza el corte que cuenta la app con lo que Dispatcharr apuntó de su origen y con los demás
aparatos que se cortaron a la vez.

Solo lógica: quien llama (api/cortes.py) lee Dispatcharr y escribe el resultado. Sin pruebas bastantes el culpable es
`sin_determinar`, con el motivo de que no se sepa. Nunca salen de aquí nombres de origen ni URL: en un canal de eventos
el nombre es el título del programa, y la URL lleva las credenciales del proveedor.
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

TYPES = frozenset(("carga", "congelado", "fallo"))
ENDS = frozenset(("solo", "reabierto", "diferido", "rendido", "abandonado"))
VIAS = frozenset(("ts", "diferido", "grabacion"))
FAILURES = frozenset(("red", "ocupado", "flujo", "decodificador", "rechazado", "cerrado", "otro"))
KINDS = frozenset(("android", "androidtv", "ios", "appletv", "lg"))

MAX_AGO = 86400.0
# La app lleva unos segundos guardados: el origen falla antes de que se note, y Dispatcharr lo apunta al acabar de reintentar.
BEFORE, AFTER = 30.0, 10.0
# Dos aparatos con distinto colchón notan lo mismo con unos segundos de diferencia.
TOGETHER = 10.0
# Dispatcharr da un origen por parado a los 10 s sin datos (connection_timeout), y la app tarda unos segundos en reabrir:
# un corte más corto que esto puede ser del origen sin que nadie lo apuntara.
NOTICED = 20.0
# Lo que tiene que haber guardado un aparato para que quedarse quieto sea cosa suya.
STOCKED = 2.0
# La velocidad de ffmpeg es la media desde que arrancó: una sana va a 1,00 o más y al principio no dice nada.
SLOW, WARMUP = 0.97, 60.0
# El estado de Dispatcharr es el de ahora: de un corte de hace más rato no dice nada.
FRESH = 120.0

LIFE = frozenset(("channel_start", "channel_stop"))
TROUBLE = frozenset(("channel_error", "channel_reconnect", "channel_failover", "channel_buffering"))


@dataclass(frozen=True)
class Cut:
    """Un corte contado por una app. `start` en segundos epoch del servidor."""
    channel: int
    start: float
    duration: float
    type: str | None = None
    end: str | None = None
    via: str | None = None
    failure: str | None = None
    buffer_s: float | None = None
    user: str = "-"
    device: str = "-"
    name: str | None = None
    kind: str | None = None
    version: str | None = None

    @property
    def until(self) -> float:
        return self.start + self.duration


@dataclass(frozen=True)
class Event:
    """Lo que interesa de un evento de Dispatcharr (/api/core/system-events/)."""
    at: float
    uuid: str
    type: str
    stream: int | None = None
    previous: int | None = None
    provider: str | None = None  # el de `previous`
    manual: bool = False


@dataclass(frozen=True)
class Verdict:
    culprit: str
    reason: str
    stream: int | None = None


def _number(v: object, hi: float) -> float | None:
    return float(v) if type(v) in (int, float) and 0 <= v <= hi else None  # type(): fuera los bool; NaN no cumple


def one_of(v: object, allowed: frozenset[str]) -> str | None:
    """Un valor de una app más nueva que este servidor no invalida el corte: queda sin decir."""
    return v if isinstance(v, str) and v in allowed else None


def clean(raw: object, now: float, **who: str | None) -> Cut | None:
    """Un corte del cuerpo de la petición, o None si no vale. `ago_s` y no una hora: el reloj de una tele puede ir mal."""
    if not isinstance(raw, dict):
        return None
    channel, ago, duration = raw.get("channel"), _number(raw.get("ago_s"), MAX_AGO), _number(raw.get("duration_s"), MAX_AGO)
    if type(channel) is not int or not 0 < channel < 2**31 or ago is None or duration is None:
        return None
    return Cut(channel, now - ago, min(duration, ago), one_of(raw.get("type"), TYPES), one_of(raw.get("end"), ENDS),
               one_of(raw.get("via"), VIAS), one_of(raw.get("failure"), FAILURES), _number(raw.get("buffer_s"), 7200), **who)


def same(a: Cut, b: Cut) -> bool:
    """El mismo corte contado dos veces: la app no recibió la respuesta y lo repite."""
    return (a.user, a.device, a.channel) == (b.user, b.device, b.channel) and abs(a.start - b.start) < 3


def together(cut: Cut, cuts: Sequence[Cut]) -> list[Cut]:
    """Los cortes de otros aparatos que coinciden con este, uno por aparato."""
    found = {c.device: c for c in cuts
             if c.device != cut.device and c.start <= cut.until + TOGETHER and cut.start <= c.until + TOGETHER}
    return list(found.values())


def _int(v: object) -> int | None:
    return v if type(v) is int else int(v) if isinstance(v, str) and v.isascii() and v.isdigit() else None


def read_events(raw: object) -> list[Event] | None:
    """Los eventos de canal de Dispatcharr, del más viejo al más nuevo; None si la respuesta no es la esperada."""
    items = raw.get("events") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return None
    out = []
    for e in items:
        if not isinstance(e, dict) or not isinstance(e.get("channel_id"), str):
            continue
        d = e["details"] if isinstance(e.get("details"), dict) else {}
        try:
            at = datetime.fromisoformat(str(e.get("timestamp"))).timestamp()
        except ValueError:
            continue
        provider = d.get("previous_provider_name")
        out.append(Event(at, e["channel_id"], str(e.get("event_type")), _int(d.get("stream_id")), _int(d.get("previous_stream_id")),
                         provider if isinstance(provider, str) else None, d.get("reason") == "manual"))
    return sorted(out, key=lambda e: e.at)


def _is_trouble(e: Event) -> bool:
    return e.type in TROUBLE or (e.type == "stream_switch" and not e.manual)


def _run(events: Sequence[Event], cut: Cut) -> tuple[list[Event], list[Event]]:
    """Lo de este canal alrededor del corte: mientras seguía abierto como cuando se cortó, y lo de después de reabrirse.
    Lo que falle tras una parada puede ser consecuencia: el proveedor aún cuenta la conexión que se acaba de soltar."""
    born = max((e.at for e in events if e.type == "channel_start" and e.at <= cut.start), default=-math.inf)
    died = min((e.at for e in events if e.type in LIFE and e.at > cut.start), default=math.inf)
    near = [e for e in events if max(cut.start - BEFORE, born) <= e.at <= cut.until + AFTER]
    return [e for e in near if e.at <= died], [e for e in near if e.at > died]


def _closed(events: Sequence[Event], cut: Cut) -> bool:
    """Dispatcharr ya había parado el canal cuando el aparato lo notó: de lo que hiciera el origen después no hay datos."""
    life = [e.type for e in events if e.type in LIFE and e.at <= cut.start]
    return bool(life) and life[-1] == "channel_stop"


def _restarted(events: Sequence[Event], cut: Cut) -> bool:
    """El canal vuelve a arrancar durante el corte sin haberse parado ni fallado: Dispatcharr se reinició."""
    last = None
    for e in events:
        if e.type == "channel_start" and last == "channel_start" and cut.start - AFTER <= e.at <= cut.until + AFTER:
            return True
        if e.type in LIFE or _is_trouble(e):
            last = e.type
    return False


def _several_providers(events: Sequence[Event], cut: Cut) -> bool:
    """Canales distintos de proveedores distintos fallan a la vez: lo común es la salida a internet del servidor."""
    seen = {(e.uuid, e.provider) for e in events
            if e.provider and _is_trouble(e) and cut.start - BEFORE <= e.at <= cut.until + AFTER}
    return any(u != v and p != q for u, p in seen for v, q in seen)


def _stream_at(events: Sequence[Event], cut: Cut, status: Mapping | None) -> int | None:
    """El origen que se veía al cortarse."""
    before = [e.stream for e in events if e.at <= cut.start and e.stream is not None]
    after = [e.previous or (e.stream if e.type in TROUBLE else None) for e in events if e.at > cut.start]
    started = _number((status or {}).get("started_at"), math.inf)
    return next((s for s in (*before[::-1], *after) if s is not None),
                _int((status or {}).get("stream_id")) if started is not None and started <= cut.start else None)


def _slow(status: Mapping | None, cut: Cut, now: float) -> bool:
    if status is None or now - cut.until > FRESH:
        return False
    if status.get("state") == "buffering":
        return True
    try:
        speed, uptime = float(status["ffmpeg_speed"]), float(status["uptime"])
    except (KeyError, TypeError, ValueError):
        return False
    # Si arrancó después del corte, habla de otra conexión.
    return speed < SLOW and uptime > max(WARMUP, now - cut.start)


def classify(cut: Cut, uuid: str | None, events: Sequence[Event] | None, status: Mapping | None, others: Sequence[Cut],
             now: float) -> Verdict:
    """El culpable más probable. `events`: todos los de Dispatcharr (None: no contestó); `status`: el canal ahora, si sigue
    abierto; `others`: together()."""
    if events is None:
        if status is None and now - cut.until <= FRESH:
            return Verdict("dispatcharr", "no_contesta")
        return Verdict("sin_determinar", "sin_eventos")
    mine = [e for e in events if e.uuid == uuid]
    run, later = _run(mine, cut)
    stream = _stream_at(mine, cut, status)
    if _restarted(mine, cut):
        return Verdict("dispatcharr", "reinicio", stream)
    if trouble := [e for e in run if _is_trouble(e)]:
        first = trouble[0]
        blamed = first.previous if first.type in ("stream_switch", "channel_failover") else first.stream
        if _several_providers(events, cut):
            return Verdict("red", "varios_proveedores_a_la_vez", blamed or stream)
        return Verdict("proveedor", "origen_caido", blamed or stream)
    if _closed(mine, cut):
        return Verdict("sin_determinar", "canal_ya_cerrado")
    if any(e.type == "stream_switch" for e in run):
        return Verdict("cambio_manual", "cambio_de_origen_pedido", stream)
    if _slow(status, cut, now):
        return Verdict("proveedor", "origen_lento", stream)
    if cut.failure == "flujo" and any(o.channel == cut.channel for o in others):
        return Verdict("proveedor", "flujo_roto_para_varios", stream)
    if others:  # ni la app ni la wifi de uno: queda el servidor, la red común o un tirón del origen que nadie apuntó
        return Verdict("sin_determinar", "varios_aparatos_a_la_vez", stream)
    if uuid is None or not events or events[0].at > cut.start - BEFORE:  # Dispatcharr solo guarda los últimos
        return Verdict("sin_determinar", "sin_eventos", stream)
    if any(_is_trouble(e) for e in later):
        return Verdict("sin_determinar", "origen_falla_al_reabrir", stream)
    if cut.failure == "decodificador":
        return Verdict("app", "decodificador", stream)
    if cut.type == "congelado" and cut.buffer_s is not None and cut.buffer_s >= STOCKED:
        return Verdict("app", "congelado_con_datos", stream)
    if cut.failure == "cerrado":  # lo cerró Dispatcharr o un proxy de por medio, y no hay apuntado por qué
        return Verdict("sin_determinar", "conexion_cerrada", stream)
    if cut.failure == "red":
        return Verdict("red", "conexion_perdida", stream)
    dry = cut.buffer_s < STOCKED if cut.buffer_s is not None else cut.type == "carga"
    if cut.failure is None and dry and cut.duration >= NOTICED:
        return Verdict("red", "sin_datos_con_el_origen_bien", stream)
    return Verdict("sin_determinar", "sin_pistas", stream)

"""Junta en un canal los orígenes de distintos proveedores que son el mismo canal, y crea los que faltan.

Solo lógica: el organizador (organizador.py) lee Dispatcharr, llama a `classify` y escribe. Solo trabaja con los grupos
del proveedor que diga el fichero de configuración (`grupos`): sin él no junta ni crea nada.

- Un canal se completa si lo creó el organizador o si todos sus orígenes salen de esos grupos. Recibe los orígenes
  libres (sin canal) cuya clave (`key`) es la de su nombre o la de alguno de los que ya tiene; nunca uno que alguien
  le quitó a mano.
- Con `crear = true`, con los demás orígenes libres de esos grupos crea un canal por clave, salvo que la clave sea de
  otro canal. Un `[[canal]]` de la configuración con `coincide` se crea siempre.
- Nunca cambia el nombre, el número ni el grupo de un canal que ya existe (salvo lo que diga la configuración), ni toca
  los canales automáticos de Dispatcharr. Solo borra los que creó él y se han quedado sin orígenes.
"""
from __future__ import annotations

import re
import tomllib
import unicodedata
from collections import Counter
from dataclasses import dataclass

TAGS = r"RAW|UHD|FHD|HD|SD|HEVC|H\.?26[45]|HDR|4K|8K|\d{3,4}P|\d{2,3}FPS|BACKUP|BK|LOW|MULTI(?:AUDIO)?"
# "ES: ", "UK| ", "M+: ": país o paquete del proveedor delante del nombre.
PREFIX_RE = re.compile(r"^\s*[A-Z0-9+.]{1,8}\s*[:|]\s*", re.I)
# "(ES)", "(BK)", "(HD)": entre paréntesis solo se quita un código de dos letras o calidades; "(CATALUNYA)" se queda.
PARENS_RE = re.compile(rf"\(\s*(?:[A-Z]{{2}}|(?:{TAGS})(?:\s+(?:{TAGS}))*)\s*\)", re.I)
TAG_RE = re.compile(rf"\b(?:{TAGS})\b|\b\d+(?:\.\d+)?\s*MB\b", re.I)
DEFAULT_GROUP = "Canales"


def _nfkc(name: str) -> str:
    """ᴿᴬᵂ -> RAW, ⁽ᴮᴷ⁾ -> (BK)."""
    return unicodedata.normalize("NFKC", name)


def _clean(name: str) -> str:
    n = PREFIX_RE.sub("", _nfkc(name))
    return TAG_RE.sub(" ", PARENS_RE.sub(" ", n))


def key(name: str) -> str:
    """Clave del canal: sin prefijo de país o proveedor ni calidades, sin tildes, en mayúsculas y solo letras y cifras."""
    n = unicodedata.normalize("NFKD", _clean(name).upper())
    return re.sub(r"[^A-Z0-9]", "", "".join(c for c in n if not unicodedata.combining(c)))


def pretty(name: str) -> str:
    """Nombre para un canal nuevo: el del proveedor sin prefijo ni calidades ni adornos."""
    return re.sub(r"^\W+|\W+$", "", " ".join(_clean(name).split()))


@dataclass(frozen=True)
class Fixed:
    """Excepción de la configuración para un canal, por su nombre."""
    name: str
    match: re.Pattern | None = None
    number: int | None = None
    group: str | None = None
    epg: str | None = None
    icon: str | None = None


@dataclass(frozen=True)
class Rules:
    groups: re.Pattern | None = None
    exclude: re.Pattern | None = None
    create: bool = False
    first_number: int | None = None
    fixed: tuple[Fixed, ...] = ()
    # Rangos de números que el organizador no toca (los que lleva otra herramienta).
    ignore: tuple[tuple[int, int], ...] = ()

    def ignored(self, ch: dict) -> bool:
        n = number(ch)
        return n is not None and any(lo <= n <= hi for lo, hi in self.ignore)


def _str(d: dict, k: str, where: str) -> str | None:
    v = d.get(k)
    if v is not None and not (isinstance(v, str) and v.strip()):
        raise ValueError(f"{where}: `{k}` tiene que ser un texto")
    return v


def _regex(d: dict, k: str, where: str, anchored: bool = False) -> re.Pattern | None:
    v = _str(d, k, where)
    try:
        return None if v is None else re.compile(rf"(?:{v})\Z" if anchored else v, re.I)
    except re.error as e:
        raise ValueError(f"{where}: `{k}` no es una expresión regular válida ({e})") from None


def _int(d: dict, k: str, where: str) -> int | None:
    v = d.get(k)
    if v is not None and not (type(v) is int and 0 < v < 100000):
        raise ValueError(f"{where}: `{k}` tiene que ser un número entero positivo")
    return v


def load_rules(text: str) -> Rules:
    """La configuración (TOML). ValueError con lo que esté mal."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"no es TOML válido ({e})") from None
    fixed, names = [], set()
    for i, c in enumerate(data.get("canal") or []):
        where = f"[[canal]] {i + 1}"
        if not isinstance(c, dict) or not _str(c, "nombre", where):
            raise ValueError(f"{where}: falta `nombre`")
        if c["nombre"] in names:
            raise ValueError(f"{where}: `{c['nombre']}` está repetido")
        names.add(c["nombre"])
        fixed.append(Fixed(c["nombre"], _regex(c, "coincide", where, anchored=True), _int(c, "numero", where),
                           _str(c, "grupo", where), _str(c, "epg", where), _str(c, "icono", where)))
    if type(data.get("crear", False)) is not bool:
        raise ValueError("`crear` tiene que ser true o false")
    ignore = []
    for r in data.get("ignorar") or []:
        m = re.fullmatch(r"\s*(\d{1,5})\s*(?:-\s*(\d{1,5})\s*)?", r) if isinstance(r, str) else None
        if not m or int(m[2] or m[1]) < int(m[1]):
            raise ValueError(f"ignorar: {r!r} no es un número ni un rango como \"1100-1199\"")
        ignore.append((int(m[1]), int(m[2] or m[1])))
    return Rules(_regex(data, "grupos", "grupos"), _regex(data, "excluir", "excluir"), data.get("crear", False),
                 _int(data, "primer_numero", "primer_numero"), tuple(fixed), tuple(ignore))


def number(ch: dict) -> int | None:
    try:
        return int(float(ch.get("channel_number")))
    except (TypeError, ValueError):
        return None


def _most(values) -> str | None:
    found = Counter(v for v in values if v)
    return found.most_common(1)[0][0] if found else None


def owned(ch: dict, state: dict) -> bool:
    """Lo creó el organizador. Con su uuid: un id reutilizado tras restaurar Dispatcharr no pasa por propio."""
    entry = state.get(str(ch.get("id")))
    return bool(entry and entry.get("propio") and entry.get("uuid") == ch.get("uuid"))


def classify(channels: list[dict], streams: list[dict], group_names: dict, rules: Rules, state: dict) -> dict:
    """Qué hay que juntar, crear y borrar. `state`: {id de canal: {uuid, propio, vistos, quitados}} de la noche anterior.

    Devuelve {"members": {id: orígenes nuevos}, "create": [canal nuevo], "delete": [id], "state": estado nuevo de los
    canales que siguen, "ambiguous": [claves de más de un canal]}. Sin `grupos` solo borra los propios vacíos."""
    by_id = {s["id"]: s for s in streams}

    def in_scope(s: dict) -> bool:
        name = group_names.get(s.get("channel_group"), "")
        return bool(rules.groups and rules.groups.search(name) and not (rules.exclude and rules.exclude.search(name)))
    scope = {s["id"] for s in streams if not s.get("is_custom") and in_scope(s)}
    fixed_by_name = {f.name: f for f in rules.fixed}
    taken = {sid for ch in channels for sid in ch.get("streams") or []}
    out = {"members": {}, "create": [], "delete": [], "state": {}, "ambiguous": []}

    completed, keys_of = [], {}
    for ch in channels:
        if ch.get("auto_created") or rules.ignored(ch):
            continue
        sids = [x for x in ch.get("streams") or [] if x in by_id]
        provider = [x for x in sids if not by_id[x].get("is_custom")]
        mine = owned(ch, state)
        if mine and not provider:
            out["delete"].append(ch["id"])
            continue
        if not (mine or ch.get("name") in fixed_by_name or provider and all(x in scope for x in provider)):
            continue
        prev = state.get(str(ch["id"])) or {}
        if prev.get("uuid") != ch.get("uuid"):
            prev = {}
        # Lo que estaba tras la última pasada y ya no está, si sigue existiendo, lo quitó alguien a mano.
        gone = {x for x in prev.get("vistos") or [] if x in by_id and x not in sids}
        removed = sorted({x for x in prev.get("quitados") or [] if x in by_id} | gone)
        completed.append((ch, sids, removed, mine))
        keys_of[ch["id"]] = {key(ch.get("name") or "")} | {key(by_id[x]["name"]) for x in provider}

    done = {ch["id"] for ch, *_ in completed}
    others = [ch for ch in channels if ch["id"] not in done and ch["id"] not in out["delete"]]
    reserved = {key(ch.get("name") or "") for ch in others} | {
        key(by_id[x]["name"]) for ch in others for x in ch.get("streams") or [] if x in by_id}
    owner: dict[str, set] = {}
    for cid, ks in keys_of.items():
        for k in ks - {""}:
            owner.setdefault(k, set()).add(cid)
    out["ambiguous"] = sorted(k for k, ids in owner.items() if len(ids) > 1)
    # Los que se completan mandan sobre otro del mismo nombre; los que se borran esta noche no cuentan.
    existing_by_name = {ch.get("name"): ch for ch in channels if ch["id"] not in done and ch["id"] not in out["delete"]} | {
        ch.get("name"): ch for ch, *_ in completed}
    blocked = {ch["id"]: set(removed) for ch, _, removed, _ in completed}

    added: dict[int, list[int]] = {}
    new: dict[str, list[dict]] = {}
    for s in streams:
        if s["id"] not in scope or s["id"] in taken or s.get("is_stale"):
            continue
        k = key(s["name"])
        f = next((f for f in rules.fixed if f.match and f.match.match(k)), None)
        if f and f.name in existing_by_name:
            target = existing_by_name[f.name]["id"]  # si es automático o ignorado, no se toca ni se duplica
        elif f:
            new.setdefault(f"={f.name}", []).append(s)
            continue
        elif k and len(owner.get(k, ())) == 1:
            target = next(iter(owner[k]))
        elif rules.create and k and k not in owner and k not in reserved:
            new.setdefault(k, []).append(s)
            continue
        else:
            continue
        if target in done and s["id"] not in blocked[target]:
            added.setdefault(target, []).append(s["id"])

    for ch, sids, removed, mine in completed:
        members = sids + added.get(ch["id"], [])
        if members != sids:
            out["members"][ch["id"]] = members
        out["state"][str(ch["id"])] = {"uuid": ch.get("uuid"), "propio": mine, "vistos": members, "quitados": removed}

    used = {n for ch in channels if (n := number(ch)) is not None}
    nxt = rules.first_number or max(used, default=0) + 1
    for k, group in new.items():
        f = fixed_by_name.get(k[1:]) if k.startswith("=") else None
        num = f.number if f and f.number and f.number not in used and not rules.ignored({"channel_number": f.number}) else None
        if num is None:
            while nxt in used or rules.ignored({"channel_number": nxt}):
                nxt += 1
            num = nxt
        used.add(num)
        out["create"].append({
            "name": f.name if f else _most(pretty(s["name"]) for s in group) or k,
            "number": num,
            "group": (f and f.group) or _most(pretty(group_names.get(s.get("channel_group"), "")) for s in group) or DEFAULT_GROUP,
            "streams": [s["id"] for s in group],
            "epg": (f and f.epg) or _most(s.get("tvg_id") for s in group),
            "icon": (f and f.icon) or _most(s.get("logo_url") for s in group),
        })
    return out


def fixed_changes(channels: list[dict], rules: Rules) -> dict[int, dict]:
    """Lo que la configuración fija en canales que ya existen y no tienen: {id: {número, grupo, epg, icono}}.
    El número solo si está libre."""
    used = {n for ch in channels if (n := number(ch)) is not None}
    out = {}
    for f in rules.fixed:
        ch = next((c for c in channels if c.get("name") == f.name and not c.get("auto_created") and not rules.ignored(c)), None)
        if ch is None:
            continue
        change = {}
        if f.number and number(ch) != f.number and f.number not in used and not rules.ignored({"channel_number": f.number}):
            change["number"] = f.number
            used.add(f.number)
        for field in ("group", "epg", "icon"):
            if getattr(f, field):
                change[field] = getattr(f, field)
        if change:
            out[ch["id"]] = change
    return out


def icon_for(ch: dict, streams_by_id: dict) -> str | None:
    """El icono que más se repite entre los orígenes del canal."""
    return _most(streams_by_id[x].get("logo_url") for x in ch.get("streams") or [] if x in streams_by_id)


def epg_index(entries: list[dict]) -> tuple[dict, dict]:
    """(tvg_id exacto -> EPGData, tvg_id en minúsculas -> EPGData); a igualdad, el escrito en minúsculas."""
    exact, lower = {}, {}
    for e in sorted(entries, key=lambda e: (e.get("tvg_id") != str(e.get("tvg_id")).lower(), e.get("id", 0))):
        if isinstance(e.get("tvg_id"), str) and e["tvg_id"]:
            exact.setdefault(e["tvg_id"], e)
            lower.setdefault(e["tvg_id"].lower(), e)
    return exact, lower


def find_epg(tvg_id: str | None, index: tuple[dict, dict]) -> dict | None:
    if not tvg_id:
        return None
    return index[0].get(tvg_id) or index[1].get(tvg_id.lower())

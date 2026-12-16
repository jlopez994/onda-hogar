"""Numerar los canales como un operador (plantilla_movistar.py): qué se mueve y la vista previa. Sin E/S."""
import hashlib
import json

from onda.canales import plantilla_movistar
from onda.canales.clasificar import Rules, key

PLANTILLA = plantilla_movistar


def exact(ch: dict) -> int | None:
    """El número del canal si es entero (un 5.1 no es el dial 5 ni se mueve)."""
    try:
        n = float(ch.get("channel_number"))
    except (TypeError, ValueError):
        return None
    return int(n) if n.is_integer() else None


def _keys(names: tuple[str, ...]) -> set[str]:
    """Claves de un dial; sin cifra al final también vale con «1» («M+ Deportes» casa con «M+ Deportes 1»)."""
    out = set()
    for k in map(key, names):
        out |= {k, k + "1"} if k and not k[-1].isdigit() else {k}
    return out - {""}


def plan(channels: list[dict], dials: tuple, rules: Rules) -> list[dict]:
    """Movimientos {id, name, from, to} para dejar los canales con los números de `dials` ((dial, nombres), …).

    El canal de cada dial va a él; si dos casan con el mismo dial, ninguno. Uno que estaba en un dial que se queda otro
    sube al primer número libre por encima del suyo. Nunca toca los automáticos, los de `ignorar` ni los que fija un
    `[[canal]]` con `numero` (la noche los volvería a poner), ni usa sus números."""
    pinned = {f.name for f in rules.fixed if f.number}
    mine = [c for c in channels if not c.get("auto_created") and not rules.ignored(c) and c.get("name") not in pinned]
    mine_ids = {c["id"] for c in mine}
    blocked = {n for c in channels if c["id"] not in mine_ids and (n := exact(c)) is not None} | {
        f.number for f in rules.fixed if f.number}
    by_key: dict[str, list[dict]] = {}
    for c in mine:
        by_key.setdefault(key(c.get("name") or ""), []).append(c)

    target: dict[int, int] = {}
    for dial, names in dials:
        if dial in blocked or rules.ignored({"channel_number": dial}):
            continue
        found = {c["id"] for k in _keys(names) for c in by_key.get(k, []) if c["id"] not in target}
        if len(found) == 1:
            target[found.pop()] = dial

    taken = set(target.values())
    stay = [c for c in mine if c["id"] not in target]
    used = blocked | taken | {n for c in stay if (n := exact(c)) is not None}
    moves = []
    for c in sorted((c for c in stay if exact(c) in taken), key=exact):
        n = exact(c) + 1
        while n in used or rules.ignored({"channel_number": n}):
            n += 1
        used.add(n)
        moves.append({"id": c["id"], "name": c.get("name") or "", "from": exact(c), "to": n, "dial": False})
    by_id = {c["id"]: c for c in mine}
    for cid, dial in target.items():
        if exact(by_id[cid]) != dial:
            old = exact(by_id[cid])
            moves.append({"id": cid, "name": by_id[cid].get("name") or "", "to": dial, "dial": True,
                          "from": old if old is not None else by_id[cid].get("channel_number")})
    return sorted(moves, key=lambda m: m["to"])


def preview(moves: list[dict], matched: int) -> dict:
    """Lo que la app enseña antes de numerar (docs/api.md). `id` cambia si cambia cualquier movimiento."""
    raw = json.dumps([(m["id"], m["to"]) for m in moves])
    return {
        "id": hashlib.sha256(raw.encode()).hexdigest()[:16],
        "template": PLANTILLA.NOMBRE, "date": PLANTILLA.FECHA, "matched": matched,
        "moves": [{"channel": m["name"], "from": m["from"], "to": m["to"], "dial": m["dial"]} for m in moves],
    }


def matched(channels: list[dict], dials: tuple, rules: Rules) -> int:
    """Cuántos canales tienen dial en la plantilla (ya en su sitio o no)."""
    keys = set().union(*(_keys(names) for _, names in dials))
    return sum(1 for c in channels if not c.get("auto_created") and not rules.ignored(c) and key(c.get("name") or "") in keys)

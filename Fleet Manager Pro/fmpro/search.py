"""Ctrl+K search: jobs, drivers, trucks, customers, events and cities in one box. Only names and places, never money."""
from flask import Blueprint, jsonify, request

from . import db
from .auth import game_scope, game_sql, login_required

bp = Blueprint("search", __name__)
PER_GROUP = 8


def _like(q):
    """A LIKE pattern that finds q anywhere, with % and _ in it taken literally."""
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def find(q):
    q = (q or "").strip()[:80]
    if len(q) < 2:
        return []
    from .pages import truck_sql
    p = _like(q)
    lk = lambda col: f"{col} LIKE ? ESCAPE '\\'"     # noqa: E731
    out = []

    jid = q[1:] if q.startswith("#") else q
    jc, ja = game_sql("j.game")
    rows = db.q(f"""SELECT j.id, j.cargo, j.source_city, j.destination_city, j.status, u.display_name FROM jobs j
                    JOIN users u ON u.id=j.user_id
                    WHERE ({lk('j.cargo')} OR {lk('j.source_city')} OR {lk('j.destination_city')} OR j.id=?) {jc}
                    ORDER BY j.id=? DESC, j.id DESC LIMIT ?""",  # nosec B608 - fixed columns; values are ? parameters
                (p, p, p, int(jid) if jid.isdigit() else -1, *ja, int(jid) if jid.isdigit() else -1, PER_GROUP))
    out += [{"group": "Jobs", "title": f"#{r['id']} {r['cargo'] or 'Load'}",
             "sub": f"{r['source_city']} → {r['destination_city']} · {r['display_name']} · {r['status'].replace('_', ' ')}",
             "url": f"/jobs/{r['id']}"} for r in rows]

    rows = db.q(f"""SELECT id, display_name, username, role FROM users WHERE status!='removed'
                    AND ({lk('display_name')} OR {lk('username')}) ORDER BY display_name LIMIT ?""",  # nosec B608
                (p, p, PER_GROUP))
    out += [{"group": "Drivers", "title": r["display_name"], "sub": r["role"].title(), "url": f"/drivers/{r['id']}"}
            for r in rows]

    tc, ta = truck_sql("game")
    rows = db.q(f"""SELECT id, brand, model, plate, status FROM trucks
                    WHERE ({lk('brand')} OR {lk('model')} OR {lk('plate')} OR {lk("brand || ' ' || model")}) {tc}
                    ORDER BY status IN ('sold','returned'), brand, model LIMIT ?""",  # nosec B608
                (p, p, p, p, *ta, PER_GROUP))
    out += [{"group": "Trucks", "title": f"{r['brand']} {r['model']}",
             "sub": " · ".join(x for x in (r["plate"], r["status"] if r["status"] != "active" else "") if x),
             "url": f"/fleet/truck/{r['id']}"} for r in rows]

    cc, ca = game_sql("game")
    rows = db.q(f"""SELECT game, company, loads FROM customer_rep WHERE {lk('company')} {cc}
                    ORDER BY loads DESC LIMIT ?""", (p, *ca, PER_GROUP))  # nosec B608
    out += [{"group": "Customers", "title": r["company"], "sub": f"{r['game'].upper()} · {r['loads']} loads",
             "url": "/customers"} for r in rows]

    ec, ea = game_sql("game")
    rows = db.q(f"""SELECT id, title, start_at, game FROM events WHERE status!='cancelled'
                    AND ({lk('title')} OR {lk('destination')} OR {lk('departure')}) {ec}
                    ORDER BY start_at DESC LIMIT ?""", (p, p, p, *ea, PER_GROUP))  # nosec B608
    out += [{"group": "Events", "title": r["title"], "sub": r["game"].upper(), "url": f"/events/{r['id']}",
             "t": r["start_at"]} for r in rows]

    g = game_scope()
    rows = db.q(f"""SELECT game, name FROM map_places WHERE {lk('name')} {'AND game=?' if g else ''}
                    ORDER BY visits DESC LIMIT ?""", (p, *((g,) if g else ()), PER_GROUP))  # nosec B608
    out += [{"group": "Cities", "title": r["name"], "sub": f"Fleet Map · {r['game'].upper()}",
             "url": f"/map?game={r['game']}"} for r in rows]
    return out


@bp.route("/api/search")
@login_required
def search():
    return jsonify(q=(request.args.get("q") or "")[:80], results=find(request.args.get("q")))

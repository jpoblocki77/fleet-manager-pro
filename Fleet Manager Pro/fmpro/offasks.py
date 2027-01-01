"""Requests a driver makes in a company's offline copy (offcopy.py, 2.2.72): claim a load, book time off, send a message, claim
an expense. They wait on the driver's PC and are sent once the company's PC is back, for up to 30 days.

The company carries each one out exactly as if the driver had pressed the button there, so its own rules decide: a load
someone else took first stays theirs. What came of it goes back to the driver's PC. Each request is done once, also when the
answer got lost and it is sent again."""
import json
import logging
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

from . import db

log = logging.getLogger("fmpro.linked")

KEEP = 30 * 86400
SHOW = 3 * 86400                       # how long an answered request stays on My companies
MOST = 50                              # waiting at once for one company
RETRY, LATER = 15, 3600                # seconds: company offline / it doesn't know requests yet
# kind: (address, its fields and their longest value, where the driver goes back to)
KINDS = {"claim": (r"/dispatch/(\d{1,18})/claim", {}, "/dispatch"),
         "timeoff": (r"/drivers/(\d{1,18})/time-off", {"start_day": 10, "end_day": 10, "note": 200, "use_pto": 1}, "/profile"),
         "message": (r"/messages", {"to": 18, "body": 2000}, "/messages"),
         "expense": (r"/expense-claims", {"category": 20, "amount": 12, "note": 200}, "/expense-claims")}
_taking, _sending = threading.Lock(), threading.Lock()


def init():
    """side 'ask': made on this PC, for a company it joined. side 'done': carried out here, for a driver of this company."""
    db.conn().executescript("""CREATE TABLE IF NOT EXISTS link_asks (
        id INTEGER PRIMARY KEY AUTOINCREMENT, side TEXT NOT NULL, link_id TEXT NOT NULL DEFAULT '', uuid TEXT NOT NULL, kind TEXT NOT NULL,
        about TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, next_at REAL NOT NULL DEFAULT 0,
        state TEXT NOT NULL DEFAULT 'waiting', result TEXT NOT NULL DEFAULT '', done_at REAL, UNIQUE(side, uuid));""")
    db.conn().commit()


def kind_of(path):
    """(kind, number in the address) of a request that may wait, or (None, 0)."""
    p = urlsplit(path).path
    for k, (pattern, _f, _b) in KINDS.items():
        m = re.fullmatch(pattern, p)
        if m:
            return k, int(m.group(1)) if m.groups() else 0
    return None, 0


def _fields(kind, form):
    return {f: str(form.get(f) or "").strip()[:top] for f, top in KINDS[kind][1].items()}


# ------------------------------------------------------------------------------------------------ the driver's PC
def add(link_id, path, body, uid, made, grant):
    """Keep a request made in the offline copy. Returns the page to go back to, or None when it can't wait."""
    kind, n = kind_of(path)
    if not kind or (kind == "timeoff" and n != uid):
        return None
    form = {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True, max_num_fields=40).items()}
    f, about = _fields(kind, form), " ".join(str(form.get("_about") or "").split())[:80]
    if (kind == "message" and not f["body"]) or (kind == "timeoff" and not f["start_day"]) or (kind == "expense" and not f["amount"]):
        return None
    if kind == "timeoff":
        about = f["start_day"] + (f" - {f['end_day']}" if f["end_day"] and f["end_day"] != f["start_day"] else "")
    elif kind == "message":
        about = (about + ": " if about else "") + f["body"][:60] + ("…" if len(f["body"]) > 60 else "")
    elif kind == "expense":
        about = f["amount"] + (f" · {f['note'][:60]}" if f["note"] else "")
    from . import linked
    mine = db.q("SELECT kind, payload FROM link_asks WHERE side='ask' AND link_id=? AND state IN ('waiting','sending')", (link_id,))
    if len(mine) >= MOST:
        return None
    back = KINDS[kind][2] + (f"?with={f['to']}" if kind == "message" and f["to"].isdecimal() else "")
    if kind in ("claim", "timeoff") and any(m["kind"] == kind and json.loads(m["payload"])["n"] == n and json.loads(m["payload"])["form"] == f for m in mine):
        return back                                     # pressed twice
    now, u = time.time(), linked.new_id()
    db.insert("link_asks", side="ask", link_id=link_id, uuid=u, kind=kind, about=about, created_at=now, next_at=now,
              payload=json.dumps({"uuid": u, "kind": kind, "n": n, "form": f, "at": now, "made": made, "grant": grant}))
    return back


def waiting(link_id):
    """What the offline copy shows as waiting: [{"id", "kind", "about", "n"}]."""
    return [{"id": r["id"], "kind": r["kind"], "about": r["about"], "n": json.loads(r["payload"])["n"]} for r in
            db.q("SELECT * FROM link_asks WHERE side='ask' AND link_id=? AND state IN ('waiting','sending') ORDER BY id", (link_id,))]


def listed(link_id):
    """For My companies: what waits, and what was answered lately."""
    return db.q("SELECT id, kind, about, state, result, created_at FROM link_asks WHERE side='ask' AND link_id=? AND (done_at IS NULL OR done_at>?) "
                "ORDER BY id DESC LIMIT 60", (link_id, time.time() - SHOW))


def cancel(ask_id, link_id=None):
    """Take back a request that hasn't been sent. True when it was still here."""
    with _sending:
        r = db.one("SELECT link_id FROM link_asks WHERE id=? AND side='ask' AND state='waiting'", (ask_id,))
        if not r or link_id not in (None, r["link_id"]):
            return False
        db.ex("DELETE FROM link_asks WHERE id=?", (ask_id,))
        return True


def dropped(link_id):
    """The driver left that company, or was removed there."""
    db.ex("DELETE FROM link_asks WHERE side='ask' AND link_id=?", (link_id,))


def _answered(r, e, ok, text):
    from .telemetry.service import local_user
    db.update("link_asks", r["id"], state="done" if ok else "refused", result=text[:300], done_at=time.time(), payload="{}")
    me = local_user()
    if me:
        db.notify(me, f"{e.get('company')}: {r['about'] or r['kind']}. {text}", "/relay/join", "success" if ok else "warning")


def send(now=None):
    """Send what waits to the companies that are back. Returns how many were answered."""
    from . import licensing, relay
    now, n, off = now or time.time(), 0, set()
    by = {e["link_id"]: e for e in relay.load()["joined"]}
    for r in db.q("SELECT * FROM link_asks WHERE side='ask' AND state='waiting' AND next_at<=? ORDER BY id LIMIT 30", (now,)):
        e = by.get(r["link_id"])
        if not e:
            dropped(r["link_id"])
            continue
        if r["created_at"] < now - KEEP:
            _answered(r, e, False, "The company's PC wasn't back within 30 days, so this wasn't sent.")
            continue
        if r["link_id"] in off:
            continue
        with _sending:
            if db.val("SELECT state FROM link_asks WHERE id=?", (r["id"],)) != "waiting":
                continue                                # taken back just now
            db.update("link_asks", r["id"], state="sending")
        wait, got = RETRY if now - r["created_at"] < 1800 else 60, None
        try:
            if not e.get("token"):
                relay._hello(e)
            a = relay.call(e, "POST", "/relay/ask", [("Content-Type", "application/json"), ("X-Agent-Token", e.get("token") or "")], r["payload"].encode())
            if a["s"] == 200:
                got = json.loads(a["b"])
            elif a["s"] == 401:
                relay._hello(e)
            else:
                wait = LATER                            # an older version: it gets them after its update
        except relay.Ended:
            relay.drop_ended(e)
            dropped(r["link_id"])
            off.add(r["link_id"])
            continue
        except (relay.Offline, licensing.ServerRefused, ConnectionError, OSError, ValueError) as ex:
            log.info("requests for %s wait: %s", e.get("company"), ex)
            off.add(r["link_id"])
        if got:
            _answered(r, e, bool(got.get("ok")), str(got.get("text") or ""))
            n += 1
        else:
            db.update("link_asks", r["id"], state="waiting", next_at=now + wait)
    db.ex("DELETE FROM link_asks WHERE COALESCE(done_at, created_at)<?", (now - KEEP - 86400,))
    return n


def wake():
    """After a start: what was being sent when the program closed is sent again (the company does it once)."""
    db.ex("UPDATE link_asks SET state='waiting' WHERE side='ask' AND state='sending'")


# ------------------------------------------------------------------------------------------------ the company
def take(app, uid, p):
    """Carry out a driver's request. Returns {"ok", "text"}, or None when it isn't one."""
    try:
        kind, n, f, u = p["kind"], int(p["n"]), _fields(p["kind"], p["form"]), str(p["uuid"])
        now = time.time()
        at, made = min(now, float(p["at"])), min(now, float(p["made"]))
        grant = str(p["grant"])
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", u) or not at > now - KEEP - 86400 or not made > 0 or not 0 <= n < 2 ** 63:
        return None
    with _taking:
        old = db.one("SELECT * FROM link_asks WHERE side='done' AND uuid=?", (u,))
        if old:
            return {"ok": old["state"] == "done", "text": old["result"]}
        aid = db.insert("link_asks", side="done", link_id=str(uid), uuid=u, kind=kind, about=_about(kind, n, f), created_at=at, done_at=now, state="refused",
                        result="The company's PC closed while doing this. Check there whether it went through.")
        ok, text = _do(app, uid, kind, n, f, at, made, grant)
        db.update("link_asks", aid, state="done" if ok else "refused", result=text[:300])
    log.info("driver #%s's request from the offline copy (%s %s): %s", uid, kind, n or "", "done" if ok else "refused")
    if not ok:
        db.notify(uid, f"A request you made while the company's PC was off didn't go through: {text}", KINDS[kind][2], "warning")
    return {"ok": ok, "text": text}


def _about(kind, n, f):
    """For "While you were away" on the Dashboard (awaylist.py)."""
    if kind == "claim":
        c = db.one("SELECT title, destination_city FROM contracts WHERE id=?", (n,))
        return (c["title"] or c["destination_city"] or "")[:80] if c else f"#{n}"
    if kind == "timeoff":
        return f["start_day"] + (f" - {f['end_day']}" if f["end_day"] and f["end_day"] != f["start_day"] else "")
    return "" if kind == "message" else f["amount"] + (f" · {f['note'][:60]}" if f["note"] else "")


def _do(app, uid, kind, n, f, at, made, grant):
    from . import offcopy
    if not offcopy.on():
        return False, "The company has turned off offline copies."
    if grant != offcopy.grant(db.one("SELECT * FROM users WHERE id=?", (uid,))):
        return False, "Your password there has changed since you made this request."
    path = {"claim": f"/dispatch/{n}/claim", "timeoff": f"/drivers/{uid}/time-off"}.get(kind) or KINDS[kind][2]
    if kind == "claim":
        c = db.one("SELECT * FROM contracts WHERE id=?", (n,))
        if not c or c["created_at"] > made + 60:        # another load got its number
            return False, "That load is no longer on Dispatch."
        if c["assigned_user_id"] == uid and c["status"] in ("assigned", "completed"):
            return True, "The load is yours."
        if c["status"] != "open":
            return False, "Someone else took this load first." if c["status"] in ("assigned", "completed") else "That load is no longer on Dispatch."
    if kind == "message" and f["to"] and not f["to"].isdecimal():
        return False, "That member isn't in the company anymore."
    status, notes = offcopy.press(app, uid, path, f, at)
    said = " ".join(m for _c, m in notes)
    bad = any(c == "error" for c, _m in notes) or status != 302
    if kind == "claim":
        mine = db.val("SELECT assigned_user_id FROM contracts WHERE id=?", (n,)) == uid
        return mine, said if said else "The load is yours." if mine else "The company's Dispatch didn't accept this."
    if kind == "message":
        return not bad, "Message sent." if not bad else "That member isn't in the company anymore." if status == 404 else said or "The company didn't accept this."
    return not bad, said or ("Done." if not bad else "The company didn't accept this.")

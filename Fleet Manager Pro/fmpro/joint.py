"""Joint projects: companies linked with a join code haul one Big Project together (bigprojects.py, over linkup.py's messages).

* The company that won the project runs it: its stages, its clock and its deadline. It picks linked companies to ask (share()),
  and each of them joins or not (answer()). Its side of it is big_project_partners.
* Those who joined get its waiting loads in their own Dispatch, as shared loads (linkup.py, contracts.link_project), except
  loads out of the winner's own storage. Whoever claims one first hauls it.
* Whoever delivers a load is paid for it (per_load()): the price, less the part paid at the start, over all loads. For another
  company that's the load's bonus, paid there. It comes off what the stage pays the winner (given()), so the customer never
  pays more than the price. The part at the start and the one for finishing early stay with the winner.
* What a load pays is settled when it's claimed (big_project_loads.share), late days off.
* The others see how it goes from a "project" message, sent when something changed and once a day: big_joint is their side.
"""
import json
import logging
import math
import time

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for

from . import bank, db
from .auth import game_sql, login_required, user

log = logging.getLogger("fmpro.linked")
bp = Blueprint("joint", __name__)

SETTING = "projects_link_accept"
QUIET_DAYS, HEAL = 8, 600           # days without a word until it's over here; seconds before an answer that got lost is sent again
SCHEMA = """
CREATE TABLE IF NOT EXISTS big_project_partners (project_id INTEGER NOT NULL, src TEXT NOT NULL, company TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'offered', at REAL NOT NULL, PRIMARY KEY (project_id, src));
CREATE TABLE IF NOT EXISTS big_joint (id INTEGER PRIMARY KEY, uuid TEXT NOT NULL UNIQUE, src TEXT NOT NULL, company TEXT NOT NULL DEFAULT '',
    game TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'open', data TEXT NOT NULL, said_at REAL NOT NULL, seen_at REAL NOT NULL,
    changed_at REAL NOT NULL, created_at REAL NOT NULL);
"""
# big_project_partners.state: offered, joined, left (they did), off (we stopped it)
# big_joint.state: open (asked, no answer yet), joined, left, done, failed, off


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    c.commit()


def on():
    return db.setting(SETTING, "1") == "1"


# ------------------------------------------------------------------------------------------------ the company that won it
def partners(pid):
    """The companies asked for a project, each with what it hauled: [{src, company, state, loads, paid}]."""
    did = {r["link_by"]: r for r in db.q("SELECT c.link_by, COUNT(*) n, SUM(l.share) paid FROM big_project_loads l JOIN contracts c ON c.id=l.contract_id WHERE l.project_id=? AND l.done=1 AND c.link_by!='' GROUP BY c.link_by", (pid,))}
    return [dict(r, loads=did[r["src"]]["n"] if r["src"] in did else 0, paid=round(did[r["src"]]["paid"] or 0, 2) if r["src"] in did else 0)
            for r in db.q("SELECT * FROM big_project_partners WHERE project_id=? ORDER BY company COLLATE NOCASE, src", (pid,))]


def given(pid):
    """What the other companies were paid for loads of each stage: {stage: money}."""
    return {r["stage"]: round(r["paid"] or 0, 2) for r in db.q("""SELECT x.stage, SUM(l.share) paid FROM big_project_loads l JOIN big_project_lines x ON x.id=l.line_id
            JOIN contracts c ON c.id=l.contract_id WHERE l.project_id=? AND l.done=1 AND c.link_by!='' GROUP BY x.stage""", (pid,))}


def per_load(p):
    """What a load of a project of ours pays the company that delivers it, if it's claimed now."""
    from . import bigprojects as big, cargomarket as cm
    price = p["our_bid"] or 0
    late = big.late_days(p, cm.state()["minute"]) if p["start_min"] is not None else 0
    return math.floor((price - round(price * big.ADVANCE, 2)) / max(1, p["loads"]) * (1 - min(1, late * big.LATE_COST)) * 100 + 1e-6) / 100


def _of(c):
    """The project of ours a shared load is for."""
    return db.one("SELECT p.* FROM big_project_loads l JOIN big_projects p ON p.id=l.project_id WHERE l.contract_id=?", (c["id"],))


def may(c, src):
    """Whether a company can have this load of a joint project of ours."""
    p = _of(c)
    return bool(on() and p and p["status"] == "won" and db.val("SELECT 1 FROM big_project_partners WHERE project_id=? AND src=? AND state='joined'", (p["id"], src)))


def load_pay(c):
    """What it pays another company: settled once somebody has it."""
    if c["link_by"]:
        return db.val("SELECT share FROM big_project_loads WHERE contract_id=?", (c["id"],), 0) or 0
    p = _of(c)
    return per_load(p) if p else 0


def claimed(c):
    p = _of(c)
    if p:
        db.ex("UPDATE big_project_loads SET share=? WHERE contract_id=?", (per_load(p), c["id"]))


def counts(c):
    """Whether a load another company brought still counts, though we took it back on the way."""
    p = _of(c)
    return bool(p and p["status"] == "won" and db.val("SELECT 1 FROM big_project_loads WHERE contract_id=? AND done=0", (c["id"],)))


def share(pid, srcs, uid):
    """Pick the linked companies a running project is shared with. Returns (ok, message)."""
    from . import linked, linkup
    with bank.lock:
        p = db.one("SELECT * FROM big_projects WHERE id=? AND status='won'", (pid,))
        if not p:
            return False, "That project isn't running."
        if not on():
            return False, "Joint projects are turned off in Settings, under Compliance."
        now, have = time.time(), {r["src"]: r for r in partners(pid)}
        firms = {x["src"]: x["company"] for x in linkup.peers()}
        if not p["link_uuid"]:
            db.update("big_projects", pid, link_uuid=linked.new_id())
        for src, name in firms.items():
            state = have[src]["state"] if src in have else ""
            if src in srcs and state in ("", "off"):
                db.ex("INSERT OR REPLACE INTO big_project_partners(project_id, src, company, state, at) VALUES (?,?,?,'offered',?)", (pid, src, name, now))
            elif src not in srcs and state not in ("", "off"):
                db.ex("UPDATE big_project_partners SET state='off', at=? WHERE project_id=? AND src=?", (now, pid, src))
    names = ", ".join(n for s, n in firms.items() if s in srcs)
    db.audit(uid, "project shared", f"#{pid}: {names or 'nobody'}")
    return True, f"Saved. This project is shared with: {names}. A company gets its loads once it joins." if names else "Saved. This project is only yours again. A load another company has claimed is still theirs to deliver."


def _story(p):
    """How a project of ours stands, for the others."""
    from . import bigprojects as big, cargomarket as cm
    lines = db.q("SELECT stage, SUM(loads) loads, SUM(done) done FROM big_project_lines WHERE project_id=? GROUP BY stage ORDER BY stage", (p["id"],))
    did = [r for r in partners(p["id"]) if r["loads"] or r["state"] == "joined"]
    got = sum(r["done"] for r in lines)
    end = p["end_min"] or cm.state()["minute"]
    return {**{k: p[k] for k in ("kind", "size", "client", "city_id", "city", "region", "loads", "days", "stage")}, "pay": per_load(p),
            "to_go": round(p["days"] - max(0, end - (end if p["start_min"] is None else p["start_min"])) / big.gametime.DAY, 2), "steps": [[r["loads"], r["done"]] for r in lines],
            "firms": [{"company": (db.setting("company_name") or "")[:60], "loads": max(0, got - sum(r["loads"] for r in did))}] + [{"company": r["company"][:60], "loads": r["loads"]} for r in did][:20]}


def _sync_ours(now):
    from . import linkup
    firms = {x["src"]: x for x in linkup.peers()}
    for p in db.q("SELECT * FROM big_projects WHERE link_uuid!='' AND status!='open'"):
        rows = db.q("SELECT * FROM big_project_partners WHERE project_id=?", (p["id"],))
        for r in rows:
            if r["src"] not in firms and r["state"] != "off":                   # that link has ended, so nobody hears from them again
                db.ex("UPDATE big_project_partners SET state='off', at=? WHERE project_id=? AND src=?", (now, p["id"], r["src"]))
                db.ex("UPDATE contracts SET status='cancelled' WHERE status='assigned' AND link_by=? AND link_project=? AND link_from=''", (r["src"], p["link_uuid"]))
                r["state"] = "off"
        if p["status"] == "won" and on() and any(r["state"] == "joined" for r in rows):
            db.ex("""UPDATE contracts SET link_uuid=lower(hex(randomblob(16))), link_project=? WHERE status='open' AND link_uuid='' AND COALESCE(game_slot,'')=''
                     AND id IN (SELECT contract_id FROM big_project_loads WHERE project_id=? AND done=0 AND own=0)""", (p["link_uuid"], p["id"]))
        story = None
        for r in rows:
            x, slot = firms.get(r["src"]), "project:" + p["link_uuid"]
            if not x:
                continue
            state = "off" if r["state"] == "off" or not on() else {"won": "open", "done": "done", "failed": "failed"}.get(p["status"], "off")
            if state != "open" and not db.val("SELECT 1 FROM link_sent WHERE slot=? AND dest=?", (slot, r["src"])):
                continue                                                          # they never heard of it
            story = story or _story(p)
            here = r["state"] == "joined"
            if linkup._due(slot, r["src"], [state, here, dict(story, to_go=math.floor(story["to_go"]))], now, daily=state == "open"):
                linkup.to(x, "project", game=p["game"], slot=slot, ref=p["link_uuid"], state=state, joined=here, project=story)


# ------------------------------------------------------------------------------------------------ the company that was asked
def rows(states=("open", "joined", "left"), limit=60):
    marks = ",".join("?" * len(states))
    gw, ga = game_sql()
    return [dress(r) for r in db.q(f"SELECT * FROM big_joint WHERE state IN ({marks}){gw} ORDER BY state='joined' DESC, id DESC LIMIT ?", (*states, *ga, limit))]  # nosec B608  # question marks, and a fixed fragment


def joined(game):
    """The ones this company hauls for in one game: for the Fleet Map."""
    return [dress(r) for r in db.q("SELECT * FROM big_joint WHERE state='joined' AND game=? ORDER BY id DESC", (game,))]


def dress(r):
    """One of them for the pages, in the shape bigprojects._dress() gives a project of ours."""
    from . import bigprojects as big
    d = json.loads(r["data"])
    icon, name, stages = big.KINDS[d["kind"]][1], big.KINDS[d["kind"]][2], [s for s, _w in big.KINDS[d["kind"]][3]]
    steps = [{"name": stages[i], "loads": n, "done": k, "pct": round(100 * k / n)} for i, (n, k) in enumerate(d["steps"])]
    mine = db.one("SELECT COUNT(*) n, SUM(bonus) paid FROM contracts WHERE link_project=? AND link_src=? AND link_state='sent'", (r["uuid"], r["src"]))
    return dict(d, id=r["id"], src=r["src"], company=r["company"], game=r["game"], state=r["state"], url=f"/projects/joint/{r['id']}", icon=icon, name=name, stages=stages, size_name=big.SIZES[d["size"]][0],
                steps=steps, got=sum(s["done"] for s in steps), stage=min(d["stage"], len(stages) - 1), mine=mine["n"], earned=round(mine["paid"] or 0, 2), changed_at=r["changed_at"])


def title(r):
    from . import bigprojects as big
    d = json.loads(r["data"])
    return f"{big.KINDS[d['kind']][2]}, {d['city']}"


def _tell(text, r, kind="info"):
    for u in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'"):
        db.notify(u["id"], text, f"/projects/joint/{r['id']}", kind)


def _end(r, state, now):
    """It's over for this company, or it left: the loads nobody here has claimed go."""
    db.update("big_joint", r["id"], state=state, changed_at=now)
    db.ex("UPDATE contracts SET status='cancelled', link_state='gone' WHERE link_project=? AND link_src=? AND status='open' AND link_state IN ('','asked')", (r["uuid"], r["src"]))


def answer(jid, join, uid):
    """Join a project another company shares, or leave it. Returns (ok, message)."""
    from . import linkup
    with bank.lock:
        r, now = db.one("SELECT * FROM big_joint WHERE id=?", (jid,)), time.time()
        x = r and linkup.peer(r["src"])
        if not r or not x or r["state"] not in ("open", "joined", "left"):
            return False, "That project isn't shared any more."
        if join and not on():
            return False, "Joint projects are turned off in Settings, under Compliance."
        if join:
            db.update("big_joint", jid, state="joined", changed_at=now)
        else:
            _end(r, "left", now)
        linkup.to(x, "projectask", ref=r["uuid"], act="join" if join else "leave")
    db.audit(uid, "joint project joined" if join else "joint project left", title(r))
    if join:
        return True, f"You joined {r['company']}'s project. Its loads come to your Dispatch in a moment."
    return True, "You left the project. A load you already claimed is still yours to deliver."


def _sync_theirs(now):
    from . import linkup
    for r in db.q("SELECT * FROM big_joint WHERE state IN ('open','joined','left')"):
        if not linkup.peer(r["src"]) or now - r["seen_at"] > QUIET_DAYS * 86400:
            if r["state"] == "joined":
                _tell(f"The joint project with {r['company']} is over here: {title(r)}. That company hasn't been heard from.", r, "warning")
            _end(r, "off", now)
        elif r["state"] == "joined" and not on():
            answer(r["id"], False, None)


def sync(now):
    with bank.lock:
        _sync_ours(now)
        _sync_theirs(now)


# ------------------------------------------------------------------------------------------------ what arrives
def clean(p, out, text, num, ident, key):
    """The fields of a "project" or "projectask" message, checked one by one (linkup.clean)."""
    from . import bigprojects as big
    out["ref"] = ident(p["ref"])
    if p["kind"] == "projectask":
        if p["act"] not in ("join", "leave"):
            return None
        out["act"] = p["act"]
        return out
    f = p["project"]
    if p["state"] not in ("open", "done", "failed", "off") or f["kind"] not in big.KINDS or p["game"] not in ("ats", "ets2"):
        return None
    steps = [[int(num(a, 1, 1000)), int(num(b, 0, 1000))] for a, b in f["steps"]]
    if len(steps) != len(big.KINDS[f["kind"]][3]) or any(b > a for a, b in steps):
        return None
    out.update(state=p["state"], joined=p.get("joined") is True, project={
        "kind": f["kind"], "size": big.KINDS[f["kind"]][0], "steps": steps, "loads": sum(a for a, _b in steps), "city_id": key(f["city_id"]), **{k: text(f.get(k), 64) for k in ("client", "city", "region")},
        "days": int(num(f["days"], 1, 1000)), "stage": int(num(f["stage"], 0, 20)), "to_go": num(f["to_go"], -10000, 1000), "pay": round(num(f["pay"], 0, 1e7), 2),
        "firms": [{"company": text(x.get("company"), 60), "loads": int(num(x["loads"], 0, 1000))} for x in f["firms"][:21]]})
    return out if out["project"]["city"] else None


def take(p):
    return _take_ask(p) if p["kind"] == "projectask" else _take_story(p)


def _take_story(p):
    from . import linkup
    from .reports import money_txt
    now = time.time()
    with bank.lock:
        r = db.one("SELECT * FROM big_joint WHERE uuid=? AND src=?", (p["ref"], p["src"]))
        if not r:
            if p["state"] != "open" or not on() or db.val("SELECT 1 FROM big_joint WHERE uuid=?", (p["ref"],)):
                return "off"
            jid = db.insert("big_joint", uuid=p["ref"], src=p["src"], company=p["company"], game=p["game"], data=json.dumps(p["project"]), said_at=p["at"], seen_at=now, changed_at=now, created_at=now)
            r = db.one("SELECT * FROM big_joint WHERE id=?", (jid,))
            _tell(f"🏗️ {p['company']} asks you to join a project: {title(r)}. It pays {money_txt(p['project']['pay'])} for each load you deliver.", r)
            return "saved"
        if p["at"] < r["said_at"] or r["state"] in ("done", "failed"):
            return "have"
        r.update(company=p["company"], data=json.dumps(p["project"]))
        db.update("big_joint", r["id"], company=r["company"], data=r["data"], said_at=p["at"], seen_at=now)
        if p["state"] == "open":
            if r["state"] == "off":
                if on():
                    db.update("big_joint", r["id"], state="open", changed_at=now)
                    _tell(f"🏗️ {p['company']} asks you to join a project: {title(r)}. It pays {money_txt(p['project']['pay'])} for each load you deliver.", r)
            elif p["joined"] != (r["state"] == "joined") and now - r["changed_at"] > HEAL:      # our answer never got there
                linkup.to(linkup.peer(p["src"]), "projectask", ref=r["uuid"], act="join" if r["state"] == "joined" else "leave")
            return "saved"
        was = r["state"]
        _end(r, "off" if was != "joined" else p["state"], now)
        if was == "joined":
            d = dress(r)
            _tell({"done": f"🏗️ The joint project with {r['company']} is finished: {title(r)}. You delivered {d['mine']} of its {d['loads']} loads for {money_txt(d['earned'])}.",
                   "failed": f"🏗️ {r['company']} was too late with the joint project: {title(r)}. A rival hauls the rest, and you keep what your loads paid.",
                   "off": f"{r['company']} doesn't share this project any more: {title(r)}. A load you already claimed is still yours to deliver."}[p["state"]], r, "success" if p["state"] == "done" else "warning")
    return "saved"


def _take_ask(p):
    from . import bigprojects as big, linkup
    with bank.lock:
        job = db.one("SELECT * FROM big_projects WHERE link_uuid=?", (p["ref"],))
        r = job and db.one("SELECT * FROM big_project_partners WHERE project_id=? AND src=?", (job["id"], p["src"]))
        if not r:
            return "off"
        if r["state"] == "off" or job["status"] != "won" or not on():
            db.ex("INSERT OR REPLACE INTO link_sent(slot, dest, digest, at) VALUES (?,?,'',0)", ("project:" + job["link_uuid"], p["src"]))      # they hear that it's over
            return "saved"
        linkup._again("project:" + job["link_uuid"], p["src"])
        state = "joined" if p["act"] == "join" else "left"
        if r["state"] != state:
            db.ex("UPDATE big_project_partners SET state=?, company=?, at=? WHERE project_id=? AND src=?", (state, p["company"], time.time(), job["id"], p["src"]))
            for u in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'"):
                db.notify(u["id"], f"{p['company']} joined your project: {big.title(job)}." if state == "joined" else f"{p['company']} left your project: {big.title(job)}.", f"/projects/{job['id']}", "success" if state == "joined" else "info")
    return "saved"


# ------------------------------------------------------------------------------------------------ pages
@bp.route("/projects/joint/<int:jid>")
@login_required
def page(jid):
    r = db.one("SELECT * FROM big_joint WHERE id=?", (jid,))
    if not r:
        abort(404)
    loads = db.q("""SELECT c.*, COALESCE(u.display_name, k.name) who FROM contracts c LEFT JOIN users u ON u.id=c.assigned_user_id LEFT JOIN crew k ON k.id=c.crew_id
                    WHERE c.link_project=? AND c.link_src=? AND (c.status IN ('open','assigned') OR c.link_state='sent') ORDER BY c.status='completed', c.id DESC LIMIT 60""", (r["uuid"], r["src"]))
    return render_template("jointproject.html", p=dress(r), loads=loads)


@bp.route("/projects/joint/<int:jid>/<any(join, leave):what>", methods=["POST"])
@login_required(role="admin")
def answer_view(jid, what):
    if not db.val("SELECT 1 FROM big_joint WHERE id=?", (jid,)):
        abort(404)
    ok, text = answer(jid, what == "join", user()["id"])
    flash(text, "success" if ok else "error")
    return redirect(url_for("joint.page", jid=jid))


@bp.route("/projects/<int:pid>/share", methods=["POST"])
@login_required(role="admin")
def share_view(pid):
    if not db.val("SELECT 1 FROM big_projects WHERE id=?", (pid,)):
        abort(404)
    ok, text = share(pid, set(request.form.getlist("firm")), user()["id"])
    flash(text, "success" if ok else "error")
    return redirect(url_for("bigprojects.project", pid=pid) + "#bp-share")

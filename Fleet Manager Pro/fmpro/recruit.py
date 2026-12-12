"""Online recruitment: the company's public Apply page lives on the Fleet Manager server (always online), because this
app only listens on this PC. Every few minutes the app publishes its company name / intro / open-closed state there
and collects new applications, which then appear on the Recruitment page. The server deletes each application once
this app confirms it has saved it."""
import json
import logging
import threading
import time

from . import db, economy, licensing, online_id, vtc_profile

MIN_AGE = 16                        # youngest driver a company may take on
log = logging.getLogger("fmpro.recruit")
EVERY = 10 * 60                     # seconds between collections
_lock = threading.Lock()


def _oo_terms():
    """The owner-operator contract offered on the online Apply page, or None while it's off in Settings."""
    from . import owneroperator, reports
    if not owneroperator.applications_open():
        return None
    return {"share": owneroperator.share(), "weeks": owneroperator.contract_weeks(),
            "insurance": reports.money_txt(owneroperator.insurance(), 2)}


def _body():
    # the company's own server ID (no licence key: Fleet Manager Pro is free; the old key only goes along until the
    # server has moved this company's Apply page and profile to the ID)
    return online_id.body(product=licensing.PRODUCT,
                company=db.setting("company_name", "") or "", intro=(db.setting("recruitment_text", "") or "")[:600],
                open=db.setting("recruitment_open") == "1", ack=[], oo=_oo_terms())


def push_profile():
    """Send the VTC Finder profile now (applications are left for the normal collection). Returns an error or None.
    The first call carries no profile, so a Fleet Manager server from before the VTC Finder is never sent one."""
    with _lock:
        body = _body()
        try:
            d = licensing._post("/v1/recruit", body, timeout=10)
            online_id.note_reply(body, d)
            if not vtc_profile.note_status(d):
                return vtc_profile.NEEDS_UPDATE
            body["profile"] = vtc_profile.payload()
            vtc_profile.note_status(licensing._post("/v1/recruit", body, timeout=10))
        except licensing.ServerRefused as e:
            return e.message
        except ConnectionError as e:
            return str(e)
    return None


def sync():
    """Publish the Apply page and collect new applications. Returns (new applications, error message or None)."""
    with _lock:
        body = _body()
        new, profile_sent = 0, False
        try:
            for _ in range(6):                               # up to 600 waiting applications per run
                d = licensing._post("/v1/recruit", body, timeout=10)
                online_id.note_reply(body, d)
                saved = []
                for a in d.get("applications") or []:
                    rid = int(a.get("id") or 0)
                    if not rid:
                        continue
                    # the same number AND the same person = already saved (a retry). Older servers reused numbers
                    # once their list was empty, so the number alone used to drop every new application.
                    if not db.val("SELECT id FROM applications WHERE remote_id=? AND name=? AND contact=?",
                                  (rid, str(a.get("name") or "")[:48] or "(no name)", str(a.get("contact") or "")[:100])):
                        new += _store(a, rid)
                    saved.append(rid)
                db.set_setting("recruit_url", str(d.get("apply_url") or "")[:200])
                db.set_setting("recruit_code", str(d.get("code") or "")[:16])
                body.pop("profile", None)
                again = bool(saved)
                if vtc_profile.note_status(d) and not profile_sent:
                    profile_sent = True
                    # nothing written here and nothing kept there: nothing to send
                    if db.setting("vtc_profile", "") or (d.get("profile") or {}).get("stored"):
                        body["profile"] = vtc_profile.payload()
                        again = True
                if not again:
                    break
                body["ack"] = saved                          # the server deletes these on the next call
            db.set_setting("recruit_synced", str(time.time()))
            db.set_setting("recruit_error", "")
        except licensing.ServerRefused as e:
            db.set_setting("recruit_error", e.message[:300])
            return new, e.message
        except ConnectionError as e:
            db.set_setting("recruit_error", str(e)[:300])
            return new, str(e)
        if new:
            for m in db.q("SELECT id FROM users WHERE role IN ('admin','owner') AND status!='removed'"):
                db.notify(m["id"], f"{new} new driver application{'s' if new > 1 else ''} from your Apply page.",
                          "/recruitment", "info")
            economy.webhook("application", f"📝 {new} new driver application{'s' if new > 1 else ''} received")
        return new, None


def waiting(u):
    """New applications for the banner on every page: those still waiting that this manager hasn't hidden.
    Returns {"n", "name", "upto"} or None (nothing new, or not a manager)."""
    from . import perms
    if not u or not perms.has("recruitment", u):
        return None
    rows = db.q("SELECT name, created_at FROM applications WHERE status='pending' AND created_at>? "
                "ORDER BY created_at DESC", (u["apps_seen"] or 0,))
    return {"n": len(rows), "name": rows[0]["name"], "upto": rows[0]["created_at"]} if rows else None


def _store(a, rid):
    age = str(a.get("age") or "")
    if age.isdecimal() and int(age) < MIN_AGE:      # an older Fleet Manager server still lets younger applicants through
        log.info("online application %s skipped: under %s", rid, MIN_AGE)
        return False
    games = a.get("games") if a.get("games") in ("ats", "ets2") else ("ats,ets2" if a.get("games") == "both" else "")
    answers = _answers(a.get("answers"))
    from . import owneroperator, referral
    oo_truck = str(a.get("oo_truck") or "").strip()[:100]
    oo = a.get("kind") == "owner_operator" and oo_truck and owneroperator.applications_open()
    ref_id, ref_text = referral.for_application(str(a.get("ref") or ""), str(a.get("referred_text") or "")
                                                or referral.from_answers(answers))
    db.insert("applications", name=str(a.get("name") or "")[:48] or "(no name)", contact=str(a.get("contact") or "")[:100],
              age=int(age) if age.isdecimal() and 0 < int(age) < 120 else None, country=str(a.get("country") or "")[:48],
              games=games, experience=str(a.get("experience") or "")[:1000], message=str(a.get("message") or "")[:2000],
              remote_id=rid, source="online", created_at=time.time(), answers=answers,
              found_via=a.get("via") if a.get("via") in ("finder", "link") else "", referred_by=ref_id, referred_text=ref_text,
              kind="owner_operator" if oo else "driver", oo_truck=oo_truck if oo else "")
    return True


def _answers(rows):
    """The answers to the company's own questions, as stored: a JSON list of [question, answer]."""
    out = [[r[0][:120], r[1][:300]] for r in (rows if isinstance(rows, list) else [])[:vtc_profile.MAX_QUESTIONS]
           if isinstance(r, list) and len(r) == 2 and all(isinstance(x, str) for x in r)]
    return json.dumps(out) if out else ""


def answers_of(text):
    try:
        rows = json.loads(text or "[]")
    except ValueError:
        return []
    return [r for r in rows if isinstance(r, list) and len(r) == 2] if isinstance(rows, list) else []


def start():
    """Collect in the background: shortly after start, then every 10 minutes."""
    def loop():
        stop = threading.Event()
        stop.wait(20)
        while True:
            try:
                sync()
            except Exception as e:                           # never let a hiccup stop the loop
                logging.getLogger(__name__).warning("recruitment sync failed: %s", e)
            stop.wait(EVERY)
    threading.Thread(target=loop, daemon=True, name="recruit").start()

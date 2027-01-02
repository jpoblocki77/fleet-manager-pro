"""Talk to Dispatch: what the AI is told about the company, as plain lines.

pick() works out from the question which sections it needs, so a question about fuel isn't slowed down or muddled by the
bills. Every figure comes from the page that owns it, already added up: a small AI gets sums wrong. Only what the driver
may see on those pages is handed over: company money needs the "finance" permission, and nobody hears another
member's bank account. Nothing here changes anything."""
import logging
import re
import time

from . import db, talkpages, units

log = logging.getLogger("fmpro.talk")
DAY, AHEAD, MOST = 86400, 30, 6                            # days ahead bills are looked for; lines in a list

# section: the words that ask for it. More than one can match.
WORDS = {
    "money": r"money|buy|business|company|doing|cash|balance|bank|account|income|earn\w*|made|make any|profit\w*|loss|losing|spen[dt]\w*|cost\w*|expens\w*|afford|broke|savings?|wages?|"
             r"pa(?:y|id) ?(?:day|check)|paychecks?|paid|loans?|debts?|owe[sd]?|owing|credit|mortgage|rich|funds?|revenue|invoices?|finances?|financial\w*",
    "bills": r"bills?|due|owe[sd]?|owing|rent|loans?|instal?lments?|payments?|tax(?:es)?|afford|insurance|mortgage|lease|upkeep",
    "service": r"service[ds]?|servicing|maintenance|repair\w*|fix\w*|shop|worn|wear|tires?|tyres?|oil change|inspect\w*|registration|registered|permit|"
               r"fleet|trucks|trailers?|work orders?|break ?down\w*|overdue",
    "loads": r"loads|contracts?|deliver(?:ed|ies)|jobs?|board|haul(?:ed)?|last (?:load|trip|delivery|run)|next (?:load|job|run)|miles (?:have|did)|kilomet\w+ (?:have|did)|"
             r"this (?:week|month)|last (?:week|month)|today|approv\w*|assigned|freight|dispatch board",
    "hours": r"hours|sleep|rest|reset|log ?book|e\.?l\.?d|licen[cs]e|c\.?d\.?l\.?|points?|medical|exam|violations?|drive today|cycle",
    "trip": r"tickets?|fine[ds]|a fine|crash\w*|accidents?|wreck\w*|cops?|police|smokey|pulled over|offen[cs]es?|red lights?|caught|how am I doing|my driving",
    "team": r"drivers?|crew|team|who|hir\w+|appl(?:y|ied|icants?|ications?)|members?|claims?|time off|day off|employees?|staff",
}
# a question only about the truck on the road: the readings are enough
LIVE = (r"fuel|gas|diesel|speed\w*|fast|deadline|late|on time|far|get there|arriv\w*|eta|destination|going|hauling|cargo|heavy|weigh\w*|damage\w*|gear|engine|"
        r"temperature|pressure|battery|lights|cruise|ad ?blue|def|range|break|stop|time is it|clock|this load|my load|odometer|truck|brake")
_WORDS = {k: re.compile(rf"\b(?:{w})\b", re.I) for k, w in WORDS.items()}
_LIVE = re.compile(rf"\b(?:{LIVE})\b", re.I)


_OWN, _OURS = re.compile(r"\b(?:I|I'm|I've|my|me|mine|myself)\b", re.I), re.compile(r"\b(?:we|we're|our|ours|us|the company\w*|company's)\b", re.I)
_SPEND = re.compile(r"\b(?:afford|spend|spare|buy|free|budget)\b", re.I)
_MY_TRUCK = re.compile(r"\b(?:my|this|the) (?:truck|rig|tractor)\b", re.I)
_CASH = re.compile(r"\b(?:money|cash|balance|bank|afford|profits?|income|loans?|savings?|revenue)\b", re.I)
_TRUCKS = re.compile(r"\b(?:trucks|fleet|which|worst|best|other|any|all|every|trailers?|shop|orders?|company)\b", re.I)


def whose(question):
    """(tell about the driver's own money, tell about the company's): only the one that was asked about, if that's clear."""
    own, ours = bool(_OWN.search(question or "")), bool(_OURS.search(question or ""))
    return own or not ours, ours or not own


def pick(question):
    """The sections a question needs: [] for one about the truck alone, all of them when it can't be told."""
    found = [k for k, w in _WORDS.items() if w.search(question or "")]
    pages = talkpages.pick(question)
    if pages:
        known = [k for k in found if not any(k in talkpages.INSTEAD.get(p, ()) for p in pages)]
        known = [k for k in known if k != "money" or _CASH.search(question)]
        found = ((["money"] if price(question) and "money" not in known else []) + pages + known)[:5]      # a small AI loses its way in more
    elif price(question) and "money" not in found:
        found.insert(0, "money")
    return found or ([] if _LIVE.search(question or "") else list(WORDS))


_FOLLOW = re.compile(r"^\W*(?:(?:ok(?:ay)?|well|so|and|but|then|right|yeah|no|joe|jackson|dispatch)\W+)*(?:what about|how about|what if|why|which|and|would|should|do you|really|are you sure|what would|what else|instead|then)\b", re.I)


def named(question):
    """The question says itself what it's about."""
    return bool(price(question) or _LIVE.search(question or "") or talkpages.pick(question) or any(w.search(question or "") for w in _WORDS.values()))


def _context(question, before):
    """What to look things up for: a follow-up ("what about a used one?") leans on what was asked before it."""
    q = question or ""
    return f"{q} {before}" if before and (not named(q) or _FOLLOW.match(q)) else q


def topic(question, before=""):
    """What the conversation is about after this question."""
    return _context(question, before)[:300] if named(question) or before else ""


def _cur(v):
    """Whole units of money, millions shortened and a minus in words: it's read out."""
    c, v = db.setting("currency", "$"), round(v or 0)
    return f"{'minus ' if v < 0 else ''}{c}" + (f"{abs(v) / 1e6:.2f}".rstrip("0").rstrip(".") + " million" if abs(v) >= 1e6 else f"{abs(v):,}")


def price(question):
    """The price named in a question ('a 200 thousand dollar truck', '$1.5 million'), or None."""
    m = re.search(r"([$€£]\s?)?(\d[\d,]*(?:\.\d+)?)\s?(thousand|grand|k|million|m)?\b(\s?(?:dollars?|bucks|euros?))?", question or "", re.I)
    if not m or not (m[1] or m[4] or (m[3] or "").lower() == "grand"):          # "20 thousand pounds" is a weight
        return None
    return float(m[2].replace(",", "")) * {"t": 1e3, "g": 1e3, "k": 1e3, "m": 1e6}.get((m[3] or " ")[0].lower(), 1)


def _spare(whose, have, owed, ask):
    """What's free to spend once the coming bills are paid, and whether the price asked about fits in it."""
    left = have - owed
    out = [f"{whose} money free to spend after the next {AHEAD} days of bills: {_cur(max(0, left))}."]
    if ask:
        out.append(f"{whose} price check for {_cur(ask)}: " + (f"YES, affordable. It would leave {_cur(left - ask)} free after those bills." if ask <= left else
                   f"ONLY JUST: there's enough in the bank now, but {_cur(ask - left)} of it is needed for bills in the next {AHEAD} days." if ask <= have else f"NO, {_cur(ask - have)} short."))
    return out


def day(t, now=None):
    """'today', 'tomorrow', 'Friday January 8 (in 7 days)'."""
    import datetime
    a, b = datetime.date.fromtimestamp(t), datetime.date.fromtimestamp(now or time.time())
    n = (a - b).days
    if n in (-1, 0, 1):
        return ("yesterday", "today", "tomorrow")[n + 1]
    return f"{a:%A %B} {a.day} ({f'in {n} days' if n > 0 else f'{-n} days ago'})"


def _n(n, one, many=None):
    return f"{n:,} {one if n == 1 else many or one + 's'}"


def _waiting(n, what, why):
    return f"YES, {_n(n, what)} {'is' if n == 1 else 'are'} waiting {why}." if n else f"No {what}s are waiting {why}."


def _month(label, m):
    if not m["in"] and not m["out"]:
        return f"{label}: nothing came in or went out."
    got = f"{label}: came in {_cur(m['in'])}, went out {_cur(m['out'])}, " + (f"a profit of {_cur(m['left'])}" if m["left"] >= 0 else f"a LOSS of {_cur(-m['left'])}")
    return got + (". Biggest costs: " + ", ".join(f"{n} {_cur(v)}" for n, v, _p in m["costs"] if n != "Everything else") if m["costs"] else "") + "."


def _bill(e, now):
    return f"{e['name'].replace(' · ', ' for ')}: {_cur(e['amount'])}, " + ("OVERDUE" if e["late"] else f"due {day(e['t'], now)}") + (f", then {_n(e['times'] - 1, 'more time')} in the next {AHEAD} days" if e["times"] > 1 else "")


def _bills(rows, now, whose):
    from . import moneypage
    if not rows:
        return [f"{whose} has no bills in the next {AHEAD} days."]
    lines = moneypage.grouped(rows)
    week = [e for e in rows if e["late"] or e["t"] < now + 7 * DAY]
    late = [e for e in rows if e["late"]]
    out = [f"{whose} bills in the next 7 days: {_cur(sum(e['amount'] for e in week))} in all. In the next {AHEAD} days: {_cur(sum(e['amount'] for e in rows))} in all.",
           f"{whose} overdue bills: " + (_cur(sum(e["amount"] for e in late)) if late else "none") + f". {whose} next bills, soonest first:"]
    out += ["- " + _bill(e, now) for e in lines[:MOST]]
    if len(lines) > MOST:
        out.append(f"- and {_n(len(lines) - MOST, 'more bill')} later")
    return out


def money(c):
    from . import bank, moneycal, moneypage, reports, savings
    out = []
    if c.finance and c.ours:
        from . import economy, investments, invoices
        now, cal = c.now, moneycal.calendar(AHEAD)
        aside = investments.balance("invest") + investments.balance("reserve")
        owed = db.val("SELECT SUM(balance) FROM loans WHERE status='active'", (), 0) or 0
        out.append(f"Company bank account: {_cur(economy.balance())}." + (f" Set aside in investments and the reserve: {_cur(aside)}." if aside >= 1 else ""))
        out += [] if not c.spend else _spare("Company", economy.balance(), cal["money_out"], c.price)
        out.append(f"The company owes on its loans: {_cur(owed)}." if owed >= 1 else "The company has no loans.")
        w = reports.ledger_totals(now - 7 * DAY, now + 1)
        t = reports.ledger_totals(moneycal._midnight(now), now + 1)
        out.append(f"Company today so far: came in {_cur(t['income_total'])}, went out {_cur(t['expense_total'])}.")
        out.append(_month("Company in the last 7 days", {"in": w["income_total"], "out": w["expense_total"], "left": w["profit"], "costs": moneypage._costs((r["category"], -r["total"]) for r in w["expense"])}))
        for label, m in moneypage.months(moneypage._company):
            out.append(_month(f"Company in {label}", m))
        out.append(f"Company forecast: the account goes below zero on {day(cal['short']['t'], now)}." if cal["short"] else
                   f"Company forecast: the account stays above zero for the next {AHEAD} days.")
        if invoices.open_total() >= 1:
            s = invoices.summary(now)
            out.append(f"Customers still owe the company {_cur(s['total'])} on {_n(len(s['open']), 'invoice')}" + (f", {_cur(s['overdue'])} of it overdue." if s["overdue"] else ".") + (f" Late fees on those so far: {_cur(s['late_fees'])}." if s["late_fees"] else ""))
    elif c.ours:
        out.append("Company money: this driver isn't allowed to see it. Say that a manager can look it up.")
    if not c.own:
        return out
    card = db.val("SELECT SUM(balance) FROM personal_loans WHERE user_id=? AND status='active'", (c.uid,), 0) or 0
    out.append(f"The driver's OWN bank account: {_cur(bank.balance(c.uid))}. Their own savings: {_cur(savings.balance(c.uid))}.")
    out += [] if not c.spend else _spare("The driver's own", bank.balance(c.uid), sum(e["amount"] for e in moneypage.my_bills(c.uid, c.now, c.now + AHEAD * DAY)), None if c.ours else c.price)
    out.append(f"The driver's pay earned and waiting for payday: {_cur(bank.pending(c.uid))}. Next payday: {day(bank.next_payday(c.now), c.now)}.")
    if card >= 1:
        out.append(f"The driver's own loans: {_cur(card)} still owed.")
    for label, m in moneypage.months(lambda a, b: moneypage._mine(c.uid, a, b)):
        out.append(_month(f"The driver's own money in {label}", m))
    return out


def bills(c):
    from . import moneycal, moneypage
    out = [] if not c.ours else _bills(moneycal.bills(moneycal.calendar(AHEAD)), c.now, "The company's") if c.finance else ["Company bills: this driver isn't allowed to see them. Say that a manager can look it up."]
    if not c.own:
        return out
    mine = moneypage.my_bills(c.uid, c.now, c.now + AHEAD * DAY)
    out += _bills(mine, c.now, "The driver's own")
    s = moneypage.runs_short(c.uid, mine)
    if s:
        out.append(f"The driver's own bank account will be {_cur(s['short'])} short for {s['name']}, due {day(s['t'], c.now)}.")
    return out


def _service(t, c):
    left = (f"service OVERDUE by {units.dist(-t['left'], c.us, 0)}" if t["left"] <= 0 else f"next service in {units.dist(t['left'], c.us, 0)}"
            + (f", about {_n(max(1, round(t['days'])), 'day')} at its usual pace" if t["days"] is not None and t["days"] < 365 else ""))
    w = {"due": ", needs a repair NOW", "soon": ", needs a repair soon", "ok": ", no repair needed"}[t["wear_status"]]
    return f"{left}; most worn part: {t['wear_part']}, {t['wear'] * 100:.0f}% worn{w}"


def service(c):
    from . import fleetplus, maint_schedule, registration
    rows, out = fleetplus.service_outlook(c.now), []
    name = lambda t: f"{t['brand']} {t['model']}" + (f" ({t['plate']})" if t["plate"] else "")      # noqa: E731
    mine = next((t for t in rows if t["id"] == c.truck), None)
    if mine:
        out.append(f"{'The truck the driver is in' if c.playing else 'The truck the driver drove last'}, {name(mine)}: {_service(mine, c)}.")
        if c.my_truck:
            reg = next((t for w, t in registration.all_rows(c.now) if w == "truck" and t["id"] == c.truck), None) if registration.on() else None
            out += [f"Its {k} {'RAN OUT ' if s['days'] < 0 else 'runs out '}{s['when']}." for k, s in (("registration", reg and reg["reg"]), ("yearly inspection", reg and reg["insp"])) if s]
            n = db.val("SELECT COUNT(*) FROM work_orders WHERE truck_id=? AND status IN ('open','in_progress')", (c.truck,), 0)
            return [*out, f"Work orders open on it: {n or 'none'}."]
    bad = [t for t in rows if t["status"] != "ok" and t is not mine]
    out.append(f"The company has {_n(len(rows), 'truck')}. " + (f"{_n(len(bad), 'other truck needs', 'other trucks need') if mine else _n(len(bad), 'truck needs', 'trucks need')} service or a repair:" if bad else
               "No other truck needs service or a repair." if mine else "None needs service or a repair."))
    out += [f"- {name(t)}: {_service(t, c)}" for t in bad[:MOST]]
    if len(bad) > MOST:
        out.append(f"- and {len(bad) - MOST} more")
    if not bad and not mine and rows:
        out.append(f"Next one up: {name(rows[0])}: {_service(rows[0], c)}.")
    if rows:
        worst = max(rows, key=lambda t: t["wear"])
        out.append(f"The worst truck in the company, by wear: {name(worst)}, its {worst['wear_part']} {worst['wear'] * 100:.0f}% worn.")
    late = len(maint_schedule.overdue())
    open_ = db.val("SELECT COUNT(*) FROM work_orders WHERE status IN ('open','in_progress')", (), 0)
    out.append(f"Work orders open: {open_}, {late} of them overdue." if open_ else "No open work orders.")
    n = db.val("SELECT COUNT(*) FROM repair_queue WHERE status IN ('queued','working')", (), 0)
    out.append(f"In the company's Repair Shop now: {n}." if n else "Nothing is in the company's Repair Shop.")
    due = [(w, t) for w, t in registration.all_rows(c.now) if t["due"]] if registration.on() else []
    for w, t in due[:MOST]:
        what = [f"{k} {'ran out ' if s['days'] < 0 else 'runs out '}{s['when']}" for k, s, is_due in (("registration", t["reg"], t["reg_due"]), ("yearly inspection", t["insp"], t["insp_due"])) if s and is_due]
        if what:
            out.append(f"{t['label']} {'(trailer)' if w == 'trailer' else ''}: {' and '.join(what)}.".replace(" :", ":"))
    if registration.on() and not due:
        out.append("No registration or yearly inspection is due soon.")
    return out


def _loads(r, c):
    return f"{_n(r['loads'], 'load')}, {units.dist(r['km'], c.us, 0)}" + (f", {_cur(r['pay'])} of freight" if c.finance or r.get("own") else "")


def loads(c):
    from . import contracts, moneycal, reports
    out, now = [], c.now
    at = "COALESCE(finished_at, started_at)"
    a, b, label = reports.month_bounds(reports.month_key(now))
    spans = (("today", moneycal._midnight(now), now + 1), ("in the last 7 days", now - 7 * DAY, now + 1), (f"in {label} so far", a, b),
             ("in " + reports.month_bounds(reports.prev_month(reports.month_key(now)))[2], *reports.month_bounds(reports.prev_month(reports.month_key(now)))[:2]))
    for who, extra, args in (("The driver", " AND user_id=?", (c.uid,)), ("The whole company", "", ())):
        parts = []
        for name, s, e in spans:
            r = db.one(f"SELECT COUNT(*) loads, COALESCE(SUM({reports.KM}),0) km, COALESCE(SUM(revenue),0) pay FROM jobs WHERE status='delivered' AND {at}>=? AND {at}<?{extra}", (s, e, *args))  # nosec B608  # fixed text
            parts.append(f"{name} {_loads(dict(r, own=bool(extra)), c)}")
        out.append(f"{who} delivered: " + "; ".join(parts) + ".")
    j = db.one(f"SELECT *, {at} t FROM jobs WHERE status='delivered' AND user_id=? ORDER BY t DESC LIMIT 1", (c.uid,))  # nosec B608  # fixed text
    if j:
        out.append(f"The driver's last delivered load: {j['cargo']} from {j['source_city']} to {j['destination_city']}, {day(j['t'], now)}, paid {_cur(j['revenue'])}, {(j['cargo_damage'] or 0) * 100:.0f}% cargo damage.")
    rows = [r for r in db.q("SELECT * FROM contracts WHERE status IN ('open','assigned') AND crew_id IS NULL ORDER BY id")]
    contracts.mark_due(rows)
    mine = [r for r in rows if r["assigned_user_id"] == c.uid]
    free = [r for r in rows if r["status"] == "open" and not r["assigned_user_id"]]
    for title, rs in (("Loads on the Dispatch Board given to the driver, besides the one they may be hauling", mine), ("Loads on the Dispatch Board nobody has taken", free)):
        out.append(f"{title}: {len(rs) or 'none'}." + (f" The {4 if len(rs) > 4 else len(rs)} with the least time:" if rs else ""))
        out += [f"- {r['cargo'] or r['title']} from {r['source_city'] or 'anywhere'} to {r['destination_city'] or 'anywhere'}"
                + (f", {r['left_h']:.0f} game hours to deliver" if r["left_h"] is not None else ", no deadline") + (f", bonus {_cur(r['bonus'])}" if r["bonus"] else "") for r in contracts.soonest(rs)[:4]]
    if c.may("job_review"):
        n = db.val("SELECT COUNT(*) FROM jobs WHERE status='pending_review'", (), 0)
        out.append(_waiting(n, "finished load", "to be approved"))
    return out


def hours(c):
    from . import cdl, compliance, medcard
    from .talk import spoken_time
    out = []
    if db.setting("hos_enabled", "1") == "1":
        k = compliance.clocks(c.uid, c.minute, c.game)
        if k:
            out.append(f"Hours of service, {k['rules_label']}. Driven since the last long rest: {spoken_time(k['drive']['used'])} of {spoken_time(k['drive']['limit'])}. "
                       f"Can still drive: {spoken_time(k['available'])}. A break of {spoken_time(k['break_len'])} is due " + (f"after {spoken_time(k['break']['left'])} more driving." if k["break"]["left"] > 0 else "NOW."))
            out.append(f"A rest of {spoken_time(k['reset_len'])} gives a full day of driving again. On-duty hours left this week: {spoken_time(k['cycle']['left'])}.")
        n = db.val("SELECT COUNT(*) FROM hos_violations WHERE user_id=? AND created_at>=?", (c.uid, c.now - 30 * DAY), 0)
        out.append(f"The driver's hours and logbook violations in the last 30 days: {n or 'none'}.")
    if cdl.enabled():
        i = cdl.info(c.uid, c.now)
        out.append({"valid": f"The driver's CDL is valid, with {i['used']} of {cdl.MAX_POINTS} points used.", "suspended": "The driver's CDL is SUSPENDED. They must pass the test again on the CDL page."}.get(i["status"], "The driver has no CDL yet."))
    if medcard.enabled():
        d = medcard.days_left(c.uid)
        out.append(f"The driver's medical card {'is good for ' + _n(d, 'more day') if d >= 0 else 'has RUN OUT: book an exam on the Medical Card page'}.")
    return out


def trip(c):
    """Tickets, crashes and other trouble on the load being hauled, or on the last one."""
    from . import cdl
    job = db.one("SELECT id, status, cargo, source_city, destination_city FROM jobs WHERE user_id=? AND status IN ('in_progress','delivered') AND COALESCE(flags,'') NOT LIKE '%demo%' "
                 "ORDER BY status='in_progress' DESC, id DESC LIMIT 1", (c.uid,))
    if not job:
        return ["The driver has no trip on record, so nothing is known about tickets or crashes."]
    now = job["status"] == "in_progress"
    which = f"{'this trip' if now else 'the last trip'} ({job['cargo']}, {job['source_city']} to {job['destination_city']})"
    rows = db.q("SELECT kind, detail, amount FROM job_events WHERE job_id=? AND (kind IN ('fine','violation') OR (kind IN ('inspection','weigh') AND amount>0)) ORDER BY id", (job["id"],))
    fines, total = {}, 0
    for r in rows:
        code, _, more = (r["detail"] or r["kind"]).partition(":")
        name = cdl.OFFENCES[code.strip()][2] if code.strip() in cdl.OFFENCES else (more.strip() or code).replace("_", " ")[:90].rstrip(". ")      # "DVIR-PRE: no pre-trip"
        n, a = fines.get(name, (0, 0))
        fines[name], total = (n + 1, a + (r["amount"] or 0)), total + (r["amount"] or 0)
    if not rows:
        return [f"Tickets, fines and crashes the game or the company fined on {which}: none."]
    return [f"Tickets, fines and crashes on {which}: {len(rows)}, costing {_cur(total)} in all.",
            *(f"- {k}: {_n(n, 'time')}, {_cur(a)}." for k, (n, a) in sorted(fines.items(), key=lambda x: -x[1][1])[:MOST])]


def team(c):
    from . import timeoff
    from .telemetry.service import HUB
    people = db.q("SELECT id, display_name FROM users WHERE status='active' AND username!='former-drivers' ORDER BY display_name")
    live = HUB.all_live()
    on = [p["display_name"] for p in people if p["id"] in live and p["id"] != c.uid]
    out = [f"The company has {_n(len(people), 'member')}: {', '.join(p['display_name'] for p in people[:20])}.",
           f"Driving in the game right now besides the driver asking: {', '.join(on) or 'nobody'}."]
    off = timeoff.off_ids()
    out.append(f"On time off today: {', '.join(p['display_name'] for p in people if p['id'] in off) or 'nobody'}.")
    crew = db.q("SELECT c.name, t.src, t.dst, t.arrive_at FROM crew c LEFT JOIN crew_trips t ON t.crew_id=c.id AND t.status='going' WHERE c.left_at IS NULL ORDER BY c.name")
    if crew:
        out.append(f"Hired crew drivers: {len(crew)}. " + "; ".join(f"{k['name']} " + (f"is hauling from {k['src']} to {k['dst']}, there {day(k['arrive_at'], c.now)}" if k["src"] else "has no load now") for k in crew[:8]) + ".")
    if c.may("recruitment"):
        out.append(_waiting(db.val("SELECT COUNT(*) FROM applications WHERE status='pending'", (), 0), "new driver application", "for an answer"))
    if c.may("expense_claims"):
        out.append(_waiting(db.val("SELECT COUNT(*) FROM expense_claims WHERE status='pending'", (), 0), "expense claim", "to be approved"))
    return out


TITLES = {"money": "MONEY", "bills": "BILLS", "service": "TRUCK SERVICE AND REPAIRS", "loads": "LOADS", "hours": "HOURS, LICENCE AND MEDICAL CARD", "trip": "TICKETS AND CRASHES", "team": "PEOPLE", **talkpages.TITLES}
MAKERS = {"money": money, "bills": bills, "service": service, "loads": loads, "hours": hours, "trip": trip, "team": team, **talkpages.MAKERS}


def truck_of(uid, v):
    """The truck the driver is in, or drove last when the game isn't running."""
    if v.get("truck_id"):
        return db.val("SELECT id FROM trucks WHERE game_truck_id=? AND plate=? AND status NOT IN ('sold','returned')", (v["truck_id"], v.get("license_plate") or ""), None)
    return db.val("SELECT id FROM trucks WHERE assigned_user_id=? AND status NOT IN ('sold','returned') AND COALESCE(quick_job,0)=0 ORDER BY COALESCE(last_seen,0) DESC, id DESC LIMIT 1", (uid,), None)


class _Who:
    """Who's asking, and what they're in."""

    def __init__(self, uid, v, now, question="", asked=""):
        from . import perms
        from .auth import units_for
        self.question, self.v = question, v
        self.price = price(question)                       # a price they asked about
        self.spend = bool(self.price or _SPEND.search(question))
        self.own, self.ours = whose(asked if _OWN.search(asked) or _OURS.search(asked) else question)
        self.my_truck = bool(_MY_TRUCK.search(question) and not _TRUCKS.search(question))
        self.uid, self.now, self.playing = uid, now, bool(v.get("truck_id"))
        self.user = db.one("SELECT * FROM users WHERE id=?", (uid,)) or {"role": "trainee", "game_pref": ""}
        self.may = lambda key: bool(perms.has(key, self.user))
        self.finance, self.boss = self.may("finance"), self.user["role"] in ("owner", "admin")
        self.game = v.get("game") if v.get("game") in ("ats", "ets2") else self.user["game_pref"] if self.user["game_pref"] in ("ats", "ets2") else "ats"
        self.us = units_for(v.get("game") or self.user["game_pref"])
        self.truck = truck_of(uid, v)
        self.minute = None
        if v.get("game_time_abs"):
            from . import compliance
            self.minute = compliance.log_min(uid, self.game, v["game_time_abs"])


def about(question, uid, v=None, now=None, before=""):
    """The company lines a question needs, or "" when it's about the truck alone. `before` is what the talk was about."""
    asked, question = question or "", _context(question, before)
    keys = pick(question) if uid else []
    if not keys:
        return ""
    now = now or time.time()
    c = _Who(uid, v or {}, now, question, asked)
    out = [f"COMPANY RECORDS (real dates; today is {time.strftime('%A %B', time.localtime(now))} {time.localtime(now).tm_mday})"]
    for k in keys:
        try:
            lines = MAKERS[k](c)
        except Exception:  # noqa: BLE001 - one section that can't be read mustn't cost the answer
            log.exception("talk: the %s section failed", k)
            continue
        out.append(f"{TITLES[k]}\n" + "\n".join(lines))
    return "\n".join(out)

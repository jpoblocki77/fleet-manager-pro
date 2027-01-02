"""Talk to Dispatch: the company's other pages, as plain lines: Budget, Drivers, Crew, CDL & Points, Big Projects, Load
Brokers, Shipper Tenders, Customer Contracts, Best Next and Best Short Loads, Weather & Roads, World Events, Fleet &
Garages, Terminals, My Garage, Marketing, Repair Shop, Fuel Contracts and Investments.

Used by talkfacts.py, in the same way: figures come from the page that owns them, already added up, and only what this
driver may see there is told. A page that's turned off says so. Nothing here changes anything."""
import re
import time

from flask import current_app, g

from . import db, units

DAY, MOST = 86400, 5

# page: the words that ask for it
WORDS = {
    "budget": r"budget\w*|overspen\w*|over ?spend\w*",
    "drivers": r"drivers?|who (?:drives|drove|delivered|earned|is the best|has the most)|driver records?",
    "crew": r"crew\w*|hired drivers?|hire (?:a|another|more|someone)|wages",
    "points": r"c\.?d\.?l\.?'?s?|points|licen[cs]e|suspend\w*|road test",
    "projects": r"(?:big )?projects?|construction sites?|building sites?",
    "brokers": r"brokers?|broker(?:ed)? (?:loads?|offers?)",
    "tenders": r"tenders?|shippers?|lanes?|bids?|bidding",
    "customers": r"customers?|clients?|reputation|contracts? with|customer contracts?",
    "next": r"(?:best|better|good|next) (?:\w+ )?(?:loads?|jobs?|runs?|hauls?)|(?:should|can|could) I (?:haul|take|run|grab|pick up)(?: next)?|(?:what|where) next",
    "short": r"short(?:er|est)?,? (?:\w+ )?(?:loads?|jobs?|runs?|hauls?|trips?)|quick (?:loads?|jobs?|runs?|hauls?)",
    "weather": r"weather|rain\w*|snow\w*|fogg?y?|storm\w*|road ?works?|road conditions?|roads (?:like|look\w*|bad|clear|icy|closed)|the roads|icy",
    "events": r"(?:world )?events?|earthquakes?|hurricanes?|wild ?fires?|floods?|flooding|blizzards?|harvest|strikes?|disasters?|going on in the world|factory boom|shortages?",
    "fleet": r"garages?|fleet|how many (?:trucks|trailers)|trailers|our trucks|idle trucks?|trucks?\b.{0,30}\b(?:idle|unused|not being used|sitting|parked up|nobody)",
    "terminals": r"terminals?|yards?|branch(?:es)?|depots?",
    "mygarage": r"my (?:own )?garage|hobby|project (?:car|truck|bike)|restor(?:e|ed|ing|ation)|my (?:own |old |classic )?(?:cars?|motorcycles?|bikes?|classics?|pickups?|hot rod)",
    "marketing": r"marketing|campaigns?|advert\w*|ads?|sponsor\w*|our name",
    "shop": r"repair shop|(?:the|our|in) shop|mechanics?|(?:parts|repair) kits?|spare parts",
    "fuelbuy": r"fuel contracts?|(?:diesel|fuel) (?:contracts?|deals?|locked|ahead)|locked (?:in )?(?:price|fuel|diesel)|pump price|(?:price|cost) of (?:diesel|fuel)|(?:diesel|fuel) (?:prices?|costs?)",
    "invest": r"invest\w*|index fund|fixed deposits?|deposits?|reserve|shares in the fund",
}
_WORDS = {k: re.compile(rf"\b(?:{w})\b", re.I) for k, w in WORDS.items()}
# a page that answers it better than these sections do: those are left out, so a small AI isn't muddled
INSTEAD = {"next": ("loads",), "short": ("loads",), "brokers": ("loads",), "tenders": ("loads",), "customers": ("loads",), "projects": ("loads",), "points": ("hours",),
           "budget": ("money", "bills"), "events": ("loads",), "terminals": ("loads",), "mygarage": ("service", "money"), "weather": ("loads",), "shop": ("service",), "invest": ("money", "bills"), "marketing": ("loads", "money"), "fuelbuy": ("loads", "money", "bills")}
NAMES = re.compile(r"^(?:the )?(?:big projects?|load brokers?|brokers?|shippers?|tenders?|customers?|world events?|weather|roads|terminals?|my garage|garages?|fleet|budget|crew|drivers?|cdl|points|best|next|short)\b", re.I)
TITLES = {"budget": "BUDGET", "drivers": "DRIVERS", "crew": "CREW (hired drivers the computer drives for)", "points": "CDL AND POINTS", "projects": "BIG PROJECTS", "brokers": "LOAD BROKERS",
          "tenders": "SHIPPER TENDERS", "customers": "CUSTOMER CONTRACTS", "next": "BEST NEXT LOADS", "short": "BEST SHORT LOADS", "weather": "WEATHER AND ROADS", "events": "WORLD EVENTS",
          "fleet": "FLEET AND GARAGES", "terminals": "TERMINALS", "mygarage": "MY GARAGE (the driver's own vehicles)", "marketing": "MARKETING", "shop": "REPAIR SHOP",
          "fuelbuy": "FUEL CONTRACTS", "invest": "INVESTMENTS"}


def pick(question):
    """The pages a question is about."""
    q = question or ""
    found = [k for k, w in _WORDS.items() if w.search(q)]
    if "mygarage" in found:                                # "my garage" isn't the company's, and a project car isn't a Big Project
        found = [k for k in found if k not in ("fleet", "projects")]
    if "short" in found and "next" in found:
        found.remove("next")
    if "crew" in found and "drivers" in found and re.search(r"\b(?:hired|crew) drivers?\b", q, re.I):
        found.remove("drivers")
    if "tenders" in found and re.search(r"\bbid", q, re.I) and not re.search(r"\b(?:tender|shipper|lane)", q, re.I):
        found = [k for k in found if k != "tenders"] if "projects" in found else [*found, "projects"]      # bids are made in both
    return found


def _tf():
    from . import talkfacts
    return talkfacts


def _list(out, rows, line, more="more"):
    out += ["- " + line(r) for r in rows[:MOST]]
    if len(rows) > MOST:
        out.append(f"- and {len(rows) - MOST} {more}")
    return out


def _in(t, now):
    """'in 5 hours', 'in 3 days'."""
    h = (t - now) / 3600
    return "any moment" if h < 1 else f"in {round(h)} hours" if h < 48 else f"in {round(h / 24)} days"


def _here(sql, c, column="game"):
    """The query for the game being played, like the pages with one game picked."""
    return sql + f" AND {column}=?", (c.game,)


def budget(c):
    from . import budget as page
    f = _tf()
    if not (c.finance or c.may("reports")):
        return ["This driver isn't allowed to see the budget. Say that a manager can look it up."]
    p = page.plan(now=c.now)
    if not p["rows"]:
        out = [f"No budget is set for {p['label']}. Limits are set on the Budget page."]
    else:
        over, warn = [r for r in p["rows"] if r["status"] == "over"], [r for r in p["rows"] if r["status"] == "warn"]
        left = p["total_limit"] - p["total_spent"]
        out = [f"{p['label']}: {f._cur(p['total_spent'])} spent of a {f._cur(p['total_limit'])} budget, " + (f"{f._cur(left)} left." if left >= 0 else f"{f._cur(-left)} OVER.") + f" {p['progress'] * 100:.0f}% of the month has passed.",
               f"Over budget: {', '.join(r['category'] for r in over) or 'nothing'}. Close to the limit, or heading over it: {', '.join(r['category'] for r in warn) or 'nothing'}."]
        _list(out, sorted(p["rows"], key=lambda r: -r["pct"]), lambda r: f"{r['category']}: {f._cur(r['spent'])} of {f._cur(r['limit'])}, {r['pct']:.0f}% used", "more categories")
    if p["unbudgeted"]:
        out.append("Spent this month without a budget: " + ", ".join(f"{r['category']} {f._cur(r['spent'])}" for r in p["unbudgeted"][:MOST]) + ".")
    return out


def drivers(c):
    from . import reports
    from .telemetry.service import HUB
    f = _tf()
    a, b, label = reports.month_bounds(reports.month_key(c.now))
    rows = db.q(f"""SELECT u.id, u.display_name n, u.role, (SELECT COUNT(*) FROM jobs WHERE user_id=u.id AND status='delivered') jobs,
                    (SELECT COALESCE(SUM({reports.KM}),0) FROM jobs WHERE user_id=u.id AND status='delivered') km,
                    (SELECT COUNT(*) FROM jobs WHERE user_id=u.id AND status='delivered' AND COALESCE(finished_at, started_at)>=? AND COALESCE(finished_at, started_at)<?) month,
                    (SELECT AVG(score) FROM jobs WHERE user_id=u.id AND status='delivered') score
                    FROM users u WHERE u.status='active' AND u.username!='former-drivers' ORDER BY month DESC, jobs DESC""", (a, b))  # nosec B608  # fixed text
    live = HUB.all_live()
    out = [f"{f._n(len(rows), 'driver')}, most loads in {label} first:"]
    _list(out, rows, lambda r: f"{r['n']}{' (the driver asking)' if r['id'] == c.uid else ''}, {r['role']}: {f._n(r['month'], 'load')} this month, {r['jobs']:,} in all, {units.dist(r['km'], c.us, 0)} in all"
          + (f", average score {r['score']:.0f}" if r["score"] else "") + (", driving now" if r["id"] in live else ""), "more drivers")
    if len(rows) > 1:
        out.append(f"Most loads ever: {max(rows, key=lambda r: r['jobs'])['n']}. Most distance ever: {max(rows, key=lambda r: r['km'])['n']}.")
    return out


def crew(c):
    from . import crew as page
    from . import crewlife, crewtrips
    f = _tf()
    rows = page.drivers()
    if not rows:
        return ["The company has no crew drivers." + ("" if page.on() else " The crew is turned off.")]
    out = [f"{f._n(len(rows), 'crew driver')}, {f._cur(sum(r['wage'] for r in rows))} a week in wages. Without a truck: {', '.join(r['name'] for r in rows if not r['truck_id']) or 'nobody'}. Room to hire: {max(0, page.room() - len(rows))} more."]
    made = {r["id"]: crewtrips.made(r["id"]) for r in rows}

    def line(r):
        t, feel = crewtrips.current(r["id"]), crewlife.feel(r)[0]
        name = feel.get("name") if isinstance(feel, dict) else feel[0] if isinstance(feel, (tuple, list)) else feel
        return (f"{r['name']}: skill {r['skill']}, feels {str(name).lower()}, " + (f"hauling {t['cargo']} from {t['src']} to {t['dst']}, there {_in(t['arrive_at'], c.now)}" if t else "no load now")
                + (f", made {f._cur(made[r['id']])} in the last 7 days" if c.finance else "") + f", {f._cur(r['wage'])} a week"
                + (", HAS GIVEN NOTICE" if r["notice_at"] else ""))
    return _list(out, rows, line, "more crew drivers")


def points(c):
    from . import cdl
    f = _tf()
    if not cdl.enabled():
        return ["CDL and points are turned off in this company."]
    i = cdl.info(c.uid, c.now)
    out = [{"valid": f"The driver's CDL is valid. {i['used']} of {cdl.MAX_POINTS} points used, {i['left']} left before it's suspended.",
            "suspended": "The driver's CDL is SUSPENDED. They must pass the test again on the CDL page."}.get(i["status"], "The driver has no CDL yet. They can take the test on the CDL page.")]
    if i["next_at"]:
        out.append(f"Without new offences the next point goes away {f.day(i['next_at'], c.now)}, and all of them by {f.day(i['clear_at'], c.now)}.")
    rows = db.q("SELECT code, points, ticket, created_at FROM licence_points WHERE user_id=? AND points>0 ORDER BY created_at DESC LIMIT 5", (c.uid,))
    out.append("The driver's latest offences with points:" if rows else "No offences with points on record.")
    return _list(out, rows, lambda r: f"{cdl.OFFENCES[r['code']][2] if r['code'] in cdl.OFFENCES else r['code']}, {f._n(r['points'], 'point')}, {f.day(r['created_at'], c.now)}" + (f", {f._cur(r['ticket'])}" if r["ticket"] else ""))


def projects(c):
    from . import bigprojects as page
    from . import cargomarket as cm
    f = _tf()
    if not page.on():
        return ["Big Projects is turned off in this company."]
    minute = cm.state()["minute"]
    sql, args = _here("SELECT * FROM big_projects WHERE status IN ('open','won')", c)
    rows = [page._dress(p, minute) for p in db.q(sql + " ORDER BY id DESC LIMIT 40", args)]
    won, offers = [p for p in rows if p["status"] == "won"], [p for p in rows if p["status"] == "open" and p["left"] > 0]
    out = [f"Projects the company is working on: {len(won) or 'none'}."]

    def going(p):
        now = next((s for s in p["steps"] if s["done"] < s["loads"]), None)
        late = f"{-p['to_go']:.0f} game days LATE" if p["to_go"] < 0 else f"{p['to_go']:.0f} game days left"
        return (f"{page.title(p)}, for {p['client']}: {p['got']} of {p['loads']} loads delivered, {late}" + (f", now at the {now['name'].lower()} stage, {now['loads'] - now['done']} loads to go in it" if now else "")
                + (f", {f._cur(p['paid'])} paid and {f._cur(p['to_come'])} to come" if c.finance else ""))
    _list(out, won, going)
    out.append(f"Projects open for bids: {len(offers) or 'none'}.")
    return _list(out, sorted(offers, key=lambda p: p["left"]), lambda p: f"{page.title(p)}, for {p['client']}: {p['loads']} loads in {p['days']} game days, bidding closes in {p['left']:.1f} game days, "
                 + (f"our bid is {f._cur(p['mine'])}" if p["mine"] else "we haven't bid"))


def brokers(c):
    from . import brokers as page
    f = _tf()
    sql, args = _here("SELECT * FROM broker_offers WHERE status='offer' AND expires_at>?", c)
    offers = [dict(o) for o in db.q(sql + " ORDER BY expires_at", (c.now, *args))]
    page._break_even(offers, c.now)
    sql, args = _here("SELECT * FROM broker_offers WHERE status='accepted'", c)
    booked = db.q(sql + " ORDER BY deadline", args)
    out = [] if page.on() else ["Load Brokers is turned off: no new offers come in."]
    out.append(f"Offers from brokers: {len(offers) or 'none'}." + (" The premium is paid on top of what the game pays for the load." if offers else ""))
    _list(out, offers, lambda o: f"{o['broker']}: {o['cargo'] or 'any cargo'} from {o['from_city']} to {o['to_city']}, premium {f._cur(o['premium'])}, offer ends {_in(o['expires_at'], c.now)}"
          + (", it would LOSE money on this lane" if o["loses"] else ""))
    if offers:
        best = max(offers, key=lambda o: o["premium"])
        out.append(f"The highest premium: {best['from_city']} to {best['to_city']}, {f._cur(best['premium'])}.")
    out.append(f"Broker loads taken and not delivered yet: {len(booked) or 'none'}.")
    _list(out, booked, lambda o: f"{o['from_city']} to {o['to_city']} for {o['broker']}, premium {f._cur(o['premium'])}" + (f", due {_in(o['deadline'], c.now) if o['deadline'] > c.now else 'OVERDUE'}" if o["deadline"] else ""))
    rel = {r["broker"]: r["score"] for r in db.q("SELECT broker, score FROM broker_relations")}
    out.append("How the brokers see us: " + ", ".join(f"{b[0]} {page.standing(rel.get(b[0], 50.0))['label'].lower()}" for b in page.BROKERS) + ".")
    return out


def tenders(c):
    from . import tenders as page
    f = _tf()
    sql, args = _here("SELECT * FROM tenders WHERE status IN ('open','active')", c)
    rows = db.q(sql + " ORDER BY COALESCE(closes_at, 0)", args)
    per, word = (1.609344, "mile") if c.us else (1.0, "kilometer")
    cur = db.setting("currency", "$")
    for t in rows:
        t["mine"] = db.val("SELECT rate FROM tender_bids WHERE tender_id=? AND bidder=?", (t["id"], page.US))
    lanes, open_ = [t for t in rows if t["status"] == "active" and t["winner"] in (None, page.US)], [t for t in rows if t["status"] == "open" and t["closes_at"] > c.now]
    out = [] if page.on() else ["Shipper Tenders is turned off: no new ones come in."]
    out.append(f"Lanes the company has won and is hauling now: {len(lanes) or 'none'}.")
    _list(out, lanes, lambda t: f"{t['shipper']}, {t['from_city']} to {t['to_city']}: {t['delivered']} of {t['loads']} loads delivered" + (f", {round(100 * t['on_time'] / t['delivered'])}% on time" if t["delivered"] else "")
          + f" (at least {t['min_on_time']}% is asked)" + (f", ends {_in(t['ends_at'], c.now)}" if t["ends_at"] else ""))
    out.append(f"Tenders open for bids: {len(open_) or 'none'}.")
    _list(out, open_, lambda t: f"{t['shipper']}, {t['from_city']} to {t['to_city']}, {units.dist(t['km'], c.us, 0)}: {t['loads']} loads over {t['weeks']} weeks, usual rate about {cur}{t['est_rate'] * per:.2f} a {word}, closes {_in(t['closes_at'], c.now)}, "
          + (f"our bid is {cur}{t['mine'] * per:.2f} a {word}" if t["mine"] else "we haven't bid"))
    ot = page.on_time_pct(now=c.now)
    if ot is not None:
        out.append(f"The company's own on-time rate in the last 60 days: {ot}%.")
    return out


def customers(c):
    from . import customers as page
    f = _tf()
    sql, args = _here("SELECT * FROM customer_deals WHERE status IN ('offer','active')", c)
    rows = db.q(sql + " ORDER BY id", args)
    active, offers = [d for d in rows if d["status"] == "active"], [d for d in rows if d["status"] == "offer"]
    what = lambda d: d["cargo"] or "any cargo"      # noqa: E731
    out = [f"Customer contracts running: {len(active) or 'none'}."]
    _list(out, active, lambda d: f"{d['company']}, {what(d)}: {d['loads_this_week'] or 0} of {d['loads_per_week']} loads done this week, {max(0, d['loads_per_week'] - (d['loads_this_week'] or 0))} to go, the week ends {_in(d['week_start'] + page.WEEK, c.now)}. "
          f"Week {d['week_no']} of {d['weeks']}, {d['bonus_pct']:.0f}% bonus, {f._cur(d['penalty'])} penalty for a missed week" + (", a renewal is waiting for an answer" if d["renewal"] else ""))
    out.append(f"Contracts on offer: {len(offers) or 'none'}.")
    _list(out, offers, lambda d: f"{d['company']}, {what(d)}: {d['loads_per_week']} loads a week for {d['weeks']} weeks, {d['bonus_pct']:.0f}% bonus, {f._cur(d['penalty'])} penalty for a missed week, offer ends {_in(d['offered_at'] + page.OFFER_DAYS * DAY, c.now)}")
    sql, args = _here("SELECT * FROM customer_rep WHERE 1=1", c)
    rep = db.q(sql + " ORDER BY score DESC, loads DESC", args)
    if rep:
        tier = lambda r: f"{r['company']} ({page.tier(r['score'])['name']}, {f._n(r['loads'], 'load')})"      # noqa: E731
        out.append("Best reputation with: " + ", ".join(tier(r) for r in rep[:4]) + "." + (f" Worst with: {tier(rep[-1])}." if len(rep) > 4 else ""))
    return out


_best = {}                                                 # the last list, while the save doesn't change
KEPT = 600


def _ranked(c, short):
    from . import nextload, savemoney
    home, state = nextload.home_city(c.uid, c.game), nextload.in_state(c.uid, c.game)
    here, _how = nextload.where_am_i(c.game, c.uid)
    hit = _best.get((c.uid, c.game, short))
    if hit and c.now - hit[0] < KEPT and hit[1] == (here, home, state):
        newest = savemoney.newest_save(hit[2]["pdir"]) if hit[2]["pdir"] else None
        if newest and hit[2]["save"] and newest["mtime"] == hit[2]["save"]["mtime"]:
            return hit[2]
    with current_app._get_current_object().test_request_context("/next-load"):        # worked out as for the page, for this driver
        g.user = c.user
        d = nextload.compute(c.user, c.game, limit=25, home=home, in_state=state, short_only=short)
    _best[(c.uid, c.game, short)] = (c.now, (here, home, state), d)
    return d


def _loads(c, short):
    f = _tf()
    d = _ranked(c, short)
    rows = d["rows"]
    what = f"loads under {d['short_label']}" if short else "loads"
    if not rows:
        return [f"No {what} can be listed: {d['err'] or 'the last save has none that fit'}."]
    late = lambda r: bool(r.get("ontime")) and r["ontime"].get("state") == "late"      # noqa: E731
    fit = [r for r in rows if not late(r)]
    per, word = (1.609344, "mile") if c.us else (1, "kilometer")
    out = [f"The best {what} in the game's job market from {(d['here'] or 'where the truck is').title()}, by the company's own profit for each {word}, best first. Figures are estimates, from the game's last save ({f.day(d['save']['mtime'], c.now) + time.strftime(' at %H:%M', time.localtime(d['save']['mtime'])) if d['save'] else 'time unknown'}):"]
    if fit and len(fit) < len(rows):
        out.append(f"Left out: {len(rows) - len(fit)} that can't be made on time with the legal rest breaks.")

    def line(r):
        return (f"{r['cargo']} from {r['from_city']} to {r['to_city']}: {units.dist(r['loaded_km'], c.us, 0)} loaded, " + (f"{units.dist(r['empty_km'], c.us, 0)} empty to get there" if r["empty_km"] >= 1 else "picked up right here")
                + f", pays about {f._cur(r['pay'])}, profit about {f._cur(r['profit'])}, {db.setting('currency', '$')}{r['per_km'] * per:.2f} a {word}" + (", too tight to make on time with the legal rest breaks" if late(r) else ""))
    out += ["- " + line(r) for r in (fit or rows)[:MOST]]
    good = fit[0] if fit else None
    out.append(f"The one to take: {good['cargo']} from {good['from_city']} to {good['to_city']}." if good else f"With the legal rest breaks none of these can be made on time. The best one all the same: {rows[0]['cargo']} from {rows[0]['from_city']} to {rows[0]['to_city']}.")
    return out


def next_load(c):
    return _loads(c, False)


def short(c):
    return _loads(c, True)


def weather(c):
    import datetime

    from . import nextload, rivals
    from . import weather as page
    f = _tf()
    if not page.on():
        return ["Weather and Roads is turned off in this company."]
    out, seen = ["This is the company's Weather and Roads page. What's outside the windshield in the game may differ."], set()
    here, how = nextload.where_am_i(c.game, c.uid)
    for label, city in (("Where the truck is" if how == "live" else "Where the last load was delivered", here), ("Where the load is going", c.v.get("destination_city"))):
        if city:
            w, t = page.at(c.game, city, c.now), page.at(c.game, city, c.now + DAY)
            seen.add(w["region"])
            out.append(f"{label}, {str(city).title()}" + (f" in {w['region']}" if w["region"] else "") + f": {w['label'].lower()} today. {w['note']} Tomorrow: {t['label'].lower()}.")
    today = page._day(c.now)
    kinds = {r: page.kind_on(c.game, r, today) for r in rivals._regions(c.game)}
    for r in kinds:
        if r not in seen and re.search(rf"\b{re.escape(r)}\b", c.question, re.I):
            out.append(f"{r}: {page.KINDS[kinds[r]][1].lower()} today, {page.KINDS[page.kind_on(c.game, r, today + datetime.timedelta(days=1))][1].lower()} tomorrow.")
    for k, (_i, name, _s, _l, _n) in page.KINDS.items():
        where = [r for r, x in kinds.items() if x == k]
        if k != "clear" and where:
            out.append(f"{name} today in {len(where)}: {', '.join(where)}.")
    out.append(f"Clear today in {f._n(sum(x == 'clear' for x in kinds.values()), 'region')}.")
    return out


def events(c):
    from . import cargomarket as cm
    from . import worldevents as page
    if not page.on():
        return ["World Events is turned off in this company."]
    rows, minute = page.live(c.game), cm.state()["minute"]
    out = [f"World events in the company's world now or on the way: {len(rows) or 'none'}."]

    def line(e):
        x = page.changes(e, minute)
        when = {"warning": "should start in", "on": "goes on for", "recovery": "is over, and the area recovers for"}[e["stage"]]
        pay = [f"loads {w} the area pay {p:+d}%" for w, p in (("into", x["in"]), ("out of", x["out"])) if p]
        return (f"{e['name']} in {e['area']}, {e['strength_name'].lower()}: {e['text']} It {when} about {max(1, round(e['left']))} more game days"
                + (f". {'It should make' if e['stage'] == 'warning' else 'Now'} {', '.join(pay)}" if pay else "") + (f", diesel {x['fuel']:+d}%" if x["fuel"] else "")
                + (f". Prices: {', '.join(g['name'].lower() + ' ' + format(g['pct'], '+d') + '%' for g in x['cargo'][:3])}" if x["cargo"] else ""))
    return _list(out, rows, line)


def fleet(c):
    from . import fleetuse
    f = _tf()
    sql, args = _here("SELECT t.*, u.display_name driver FROM trucks t LEFT JOIN users u ON u.id=t.assigned_user_id WHERE t.status NOT IN ('sold','returned') AND COALESCE(t.quick_job,0)=0", c, "t.game")
    trucks = db.q(sql + " ORDER BY t.brand, t.model", args)
    free = [t for t in trucks if not t["assigned_user_id"]]
    free = [t for t in free if not db.val("SELECT 1 FROM crew WHERE truck_id=? AND left_at IS NULL", (t["id"],))]
    name = lambda t: f"{t['brand']} {t['model']}" + (f" ({t['plate']})" if t["plate"] else "")      # noqa: E731
    n = db.val("SELECT COUNT(*) FROM trailers WHERE status NOT IN ('sold','returned')", (), 0)
    out = [f"The company has {f._n(len(trucks), 'truck')} and {f._n(n, 'trailer')}. Trucks nobody drives: {len(free) or 'none'}" + (f": {', '.join(name(t) for t in free[:MOST])}." if free else "."), "Trucks:"]
    _list(out, sorted(trucks, key=lambda t: -(t["odometer"] or 0)), lambda t: f"{name(t)}: {units.dist(t['odometer'] or 0, c.us, 0)} on it, driven by {t['driver'] or 'nobody in the company' if t in free or t['driver'] else 'a crew driver'}", "more trucks")
    sql, args = _here("SELECT g.*, (SELECT COUNT(*) FROM trucks WHERE garage_id=g.id AND status NOT IN ('sold','returned')) used FROM garages g WHERE 1=1", c, "g.game")
    rows = db.q(sql + " ORDER BY city", args)
    out.append(f"Garages: {len(rows) or 'none'}." + (f" Upkeep of all of them: {f._cur(sum(g['upkeep_per_week'] or 0 for g in rows))} a week." if rows else ""))
    _list(out, rows, lambda g: f"{g['city']}, {g['size']}: {g['used']} of {g['slots']} spaces used", "more garages")
    if c.boss or c.user["role"] == "dispatcher":
        idle = fleetuse.idle(game=c.game)
        if idle:
            out.append(f"Trucks sitting idle (no load for a long time), already counted: {len(idle)}. The costliest: {', '.join(t['name'] for t in idle[:MOST])}.")
    return out


def terminals(c):
    from . import reports
    from . import terminals as page
    f = _tf()
    month = reports.month_key(c.now)
    sql, args = _here("SELECT t.*, u.display_name manager FROM terminals t LEFT JOIN users u ON u.id=t.manager_id WHERE t.status='open'", c, "t.game")
    rows = [dict(t, used=page.used_slots(t["id"]), pnl=page.pnl(t["id"], month)) for t in db.q(sql + " ORDER BY t.name", args)]
    for t in rows:
        t["met"] = page.target_met(t, t["pnl"])
    if not rows:
        return ["The company has no terminals." + ("" if page.on() else " Terminals is turned off.")]
    rows.sort(key=lambda t: (not t["met"], -t["pnl"]["net"], -t["pnl"]["loads"]))
    out = [f"{f._n(len(rows), 'terminal')}, the best one this month first:"]

    def line(t):
        p, money = t["pnl"], c.finance or c.boss or t["manager_id"] == c.uid
        aim = [x for x in (f"{t['target_loads']} loads" if t["target_loads"] else "", f._cur(t["target_net"]) if t["target_net"] and money else "") if x]
        return (f"{t['name']} in {t['city']}, run by {t['manager'] or 'nobody'}: {t['used']} of {t['slots']} truck spaces used, {f._n(p['loads'], 'load')} this month"
                + ((f", a profit of {f._cur(p['net'])} after rent" if p["net"] >= 0 else f", a LOSS of {f._cur(-p['net'])} after rent") + f", rent {f._cur(page.rent_of(t))} a month" if money else "")
                + (f", target {' and '.join(aim)}: {'met' if t['met'] else 'not met yet'}" if aim else ""))
    _list(out, rows, line, "more terminals")
    n = len(page.pending_requests()) if c.boss else 0
    if n:
        out.append(f"Requests from terminal managers waiting for an answer: {n}.")
    return out


def my_garage(c):
    from . import mygarage as page
    f = _tf()
    if not page.enabled():
        return ["My Garage is turned off in this company."]
    own = page.info(c.uid)
    if not own["rows"]:
        return ["The driver owns no vehicles of their own yet. The ads are on the My Garage page."]
    out = [f"The driver owns {f._n(len(own['rows']), 'vehicle')}, worth {f._cur(own['worth'])} in all. They cost {f._cur(own['weekly'])} a week." + (f" {own['stored']} in paid storage." if own["stored"] else "")]
    return _list(out, own["rows"], lambda r: f"{r['name']}: " + ("fully restored" if r["done"] else (f"{' and '.join(page.STAGES[:r['stage']]).lower()} done" if r["stage"] else "nothing restored yet") + (f", the work on {str(r['now']).lower()} is under way, ready {_in(r['work_until'], c.now)}" if r["working"]
                 else f", next is {str(r['now']).lower()} for {f._cur(r['cost'])}")) + f", worth {f._cur(r['value'])} now, {f._cur(r['put_in'])} put in")


def marketing(c):
    from . import marketing as page
    f = _tf()
    if not page.on():
        return ["Marketing is turned off in this company."]
    rows = page.running(c.now, c.game)
    where = lambda r: "the whole country" if r["region"] == page.NATIONAL else r["region"]      # noqa: E731
    out = [f"Advertising campaigns running: {len(rows) or 'none'}."]
    _list(out, rows, lambda r: f"{page.LEVELS.get(r['level'], (r['level'],))[0]} campaign in {where(r)}: broker premiums {r['boost'] * 100:.0f}% higher, ends {_in(r['ends_at'], c.now)}"
          + (f", cost {f._cur(r['cost'])}" if c.finance or c.boss else ""))
    rep = page.reputation(c.now)
    out.append(f"The company's public reputation from sponsorships: {rep:.0f} of 100. It adds {page.rep_bonus(c.now) * 100:.1f}% to broker premiums and fades over {page.FADE_DAYS} days.")
    s = db.one("SELECT cause, created_at FROM sponsorships ORDER BY created_at DESC LIMIT 1")
    out.append(f"The last sponsorship: {s['cause']}, {f.day(s['created_at'], c.now)}." if s else "The company hasn't sponsored anything yet.")
    return out


def shop(c):
    from . import shop as page
    f = _tf()
    if not page.on():
        return ["The Repair Shop is turned off in this company."]
    rows = db.q("""SELECT q.*, COALESCE(t.brand, '') brand, COALESCE(t.model, tr.name) model, m.name mechanic FROM repair_queue q LEFT JOIN trucks t ON t.id=q.truck_id LEFT JOIN trailers tr ON tr.id=q.trailer_id
                   LEFT JOIN mechanics m ON m.id=q.mechanic_id WHERE q.status IN ('working','queued') AND COALESCE(t.id, tr.id) IS NOT NULL ORDER BY q.status='queued', q.created_at""")
    working, mechs = [r for r in rows if r["status"] == "working"], page.mechanics()
    kits, need = page.kits(), sum(r["kits"] or 0 for r in rows if r["status"] == "queued")
    out = [f"In the shop: {len(working) or 'nothing'} being worked on, {len(rows) - len(working) or 'nothing'} waiting."]
    _list(out, rows, lambda r: f"{r['brand']} {r['model']}".strip() + f", {r['wear_pct']:.0f}% wear: " + (f"{r['mechanic'] or 'a mechanic'} is on it, done {_in((r['started_at'] or c.now) + page.hours_of(r) * 3600, c.now)}" if r["status"] == "working"
          else f"waiting, needs {r['kits']} kits and about {page.hours_of(r):.0f} hours of work"))
    busy = {r["mechanic_id"] for r in working}
    out.append(f"Parts kits in stock: {kits}." + (f" The waiting ones need {need}" + (", which is enough." if kits >= need else f": {need - kits} SHORT.") if need else ""))
    out.append(f"Mechanics: {len(mechs) or 'none'}" + (f", {f._cur(sum(m['wage'] for m in mechs))} a week in wages: " + ", ".join(f"{m['name']} ({page.LEVEL_NAMES.get(int(m['level'] or 2), 'Mechanic').lower()}, {'working' if m['id'] in busy else 'free'})" for m in mechs[:6]) if mechs else "") + ".")
    return out


def fuelbuy(c):
    from . import fuelcontracts as page
    f = _tf()
    if not page.on():
        return ["Fuel Contracts is turned off in this company."]
    unit, cur = "gallon" if page.gal(c.game) else "liter", db.setting("currency", "$")
    left = page.left(c.game, c.now)
    out = [f"Average pump price of diesel today: {cur}{page.unit_price(c.game, page.pump_price(c.game)):.2f} a {unit}. A fuel contract signed today locks in {cur}{page.unit_price(c.game, page.locked_price(c.game)):.2f} for {page.DAYS} days.",
           f"Diesel bought ahead and not used yet: {page.vol(c.game, left) if left >= 1 else 'none'}."]
    rows = db.q("SELECT * FROM fuel_contracts WHERE status='open' AND game=? AND ends_at>? ORDER BY ends_at", (c.game, c.now))
    return _list(out, rows, lambda r: f"a contract at {cur}{page.unit_price(c.game, r['price']):.2f} a {unit}: {page.vol(c.game, r['litres'] - r['used'])} of {page.vol(c.game, r['litres'])} left, runs out {_in(r['ends_at'], c.now)}, unused fuel is lost then, saved {f._cur(r['saved'])} so far")


def invest(c):
    from . import investments as page
    f = _tf()
    if not c.finance:
        return ["This driver isn't allowed to see the investments. Say that a manager can look it up."]
    if not page.on():
        return ["Investments is turned off in this company."]
    deps = db.q("SELECT * FROM invest_deposits WHERE status='open' ORDER BY matures_at")
    units_, cost = page.holding()
    now, before = page.price(c.now), page.price(c.now - page.WEEK)
    out = [f"{page.FUND}: " + (f"the company holds {f._cur(units_ * now)} of it, bought for {f._cur(cost)}, so it's {'up' if units_ * now >= cost else 'DOWN'} {f._cur(abs(units_ * now - cost))}." if units_ > 0.0001 else "the company holds none.")
           + f" Its price this week is {db.setting('currency', '$')}{now:.2f}, {(now / before - 1) * 100:+.1f}% on last week.",
           f"Fixed deposits open: {len(deps) or 'none'}" + (f", {f._cur(sum(d['amount'] for d in deps))} in all." if deps else ".")]
    _list(out, deps, lambda d: f"{f._cur(d['amount'])} at {d['rate']:g}% for {d['weeks']} weeks, pays back {f.day(d['matures_at'], c.now)} with {f._cur(page.interest_of(d))} interest")
    out.append(f"Emergency reserve: {f._cur(page.balance('reserve'))} of a {f._cur(page.reserve_target())} target. It pays for repairs and fines.")
    return out


MAKERS = {"marketing": marketing, "shop": shop, "fuelbuy": fuelbuy, "invest": invest, "budget": budget, "drivers": drivers, "crew": crew, "points": points, "projects": projects, "brokers": brokers, "tenders": tenders, "customers": customers, "next": next_load, "short": short,
          "weather": weather, "events": events, "fleet": fleet, "terminals": terminals, "mygarage": my_garage}

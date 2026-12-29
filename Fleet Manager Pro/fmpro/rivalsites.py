"""Sites the rival companies own (rivals.py): farms, wells and factories like the company's own (industries.py).

* While Industries is on, a rival may own up to MOST of them, in its home region when they can stand there. The first ones
  it simply has; later ones it buys from its cash, a WEEKLY share of their price comes in every week, and one that runs
  out of money sells them before it goes broke.
* They count in what a rival is worth (mergers.valuation), at what they'd sell for. A rival the company owns shares of gets
  none for nothing, so nobody's shares jump.
* Whoever makes a cargo wants the supply deals for it too (supplydeals.py).
* Buying or taking over a rival brings its sites along. One the company has no place for is sold.
"""
import random
import time

from . import cargomarket as cm, db, industries

MOST = 3
FIRST = (0, 1, 1, 2)                     # how many a rival has to begin with, one of these
WEEKLY = 0.02                            # of a site's price, what it earns a rival in a week
BUYS = 0.25                              # chance in a week that a rival with the money buys one
SCHEMA = """
CREATE TABLE IF NOT EXISTS rival_sites (
    id INTEGER PRIMARY KEY, rival_id INTEGER NOT NULL, kind TEXT NOT NULL, good TEXT NOT NULL, game TEXT NOT NULL, city_id TEXT NOT NULL, city TEXT NOT NULL,
    region TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL);
"""


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    if "sited" not in {r[1] for r in c.execute("PRAGMA table_info(rivals)")}:
        c.execute("ALTER TABLE rivals ADD COLUMN sited INTEGER NOT NULL DEFAULT 0")       # it has been given its first sites
    c.commit()


def of(rid):
    return [dict(x, k=industries.SITES[x["kind"]], g=cm.GOODS[x["good"]]) for x in db.q("SELECT * FROM rival_sites WHERE rival_id=? ORDER BY id", (rid,)) if x["kind"] in industries.SITES]


def value(rid, share=industries.BACK):
    """What a rival's sites count for: what they'd sell for."""
    return round(sum(industries.price(x["kind"]) * share for x in of(rid)), 2)


def makers(good, game):
    """The rivals still trading that make a cargo."""
    from . import rivals
    if not rivals.on():
        return []
    return db.q("SELECT DISTINCT r.* FROM rivals r JOIN rival_sites x ON x.rival_id=r.id WHERE r.status='active' AND r.game=? AND x.good=? ORDER BY r.id", (game, good))


def earns(r, worth):
    """A supply deal went to a rival: a tenth of it is left over."""
    db.ex("UPDATE rivals SET cash=ROUND(cash+?, 2) WHERE id=?", (worth * .1, r["id"]))


def steps_in(d):
    """A customer that lost the company goes to a rival that makes the same. Returns it, or None."""
    r = next(iter(makers(d["good"], d["game"])), None)
    if r:
        earns(r, d["tons"] * d["price"] * max(1, d["weeks"] - d["week"]))
    return r


def _add(r, rng, all_, now, most=None):
    """One more site for a rival, in its home region when there's a city for one. Returns it, or None."""
    from . import rivals
    taken = {(x["kind"], x["city_id"]) for x in db.q("SELECT kind, city_id FROM rival_sites WHERE game=? UNION SELECT kind, city_id FROM industry_sites WHERE game=?", (r["game"], r["game"]))}
    kinds = [k for k in industries.SITES if most is None or industries.price(k) <= most]
    rng.shuffle(kinds)
    here = [c for c in all_.values() if c["game"] == r["game"]]
    home = [c for c in here if (c["region"] or rivals.region_of(r["game"], c["city"])).lower() == r["home"].lower()]
    for near in (home, here):
        for kind in kinds:
            could = [c for c in near if industries.stands(c, kind) and (kind, c["city_id"]) not in taken]
            if could:
                c = rng.choice(could)
                x = dict(rival_id=r["id"], kind=kind, good=rng.choice(industries.SITES[kind]["goods"]), game=r["game"], city_id=c["city_id"], city=c["city"], region=c["region"], created_at=now)
                db.insert("rival_sites", **x)
                return x
    return None


def process(now=None):
    """The first sites of the rivals that have none yet. From rivals.process(), in the background loop."""
    from . import rivalshares
    if not industries.enabled():
        return 0
    new = db.q("SELECT * FROM rivals WHERE sited=0 AND status='active'")
    if not new:
        return 0
    all_, n = cm.cities(), 0
    for r in new:
        if not any(c["game"] == r["game"] for c in all_.values()):
            continue                                     # a game nobody here plays yet
        rng = random.Random(f"fmp-rivalsites-{r['id']}-{r['name']}")  # nosec B311  # game randomness, not security
        db.update("rivals", r["id"], sited=1)
        if not rivalshares.holding(r["id"])[0]:
            n += sum(bool(_add(r, rng, all_, now or time.time())) for _ in range(rng.choice(FIRST)))
    return n


def week(r, cash, rng, now):
    """A rival's week with its sites. Returns its cash after it."""
    mine = of(r["id"])
    if industries.enabled():
        cash += sum(industries.price(x["kind"]) for x in mine) * WEEKLY
    while cash < 0 and mine:
        x = mine.pop()
        db.ex("DELETE FROM rival_sites WHERE id=?", (x["id"],))
        cash += industries.price(x["kind"]) * industries.BACK
    if industries.enabled() and len(mine) < MOST and cash > 0 and rng.random() < BUYS:
        x = _add(r, rng, cm.cities(), now, cash / 1.5)
        if x:
            cash -= industries.price(x["kind"])
            _tell(f"{r['name']} bought a {industries.SITES[x['kind']]['name'].lower()} in {x['city']}.")
    return cash


def _tell(text):
    from . import rivals
    rivals._tell_owner(text, "info")


def gone(rid):
    db.ex("DELETE FROM rival_sites WHERE rival_id=?", (rid,))


def join(r, now, share=None):
    """A bought rival's sites become the company's own. What was paid for one is what it counted for in the price
    (share: of what a new one costs). Returns a sentence about them, "" when there were none."""
    from . import bank
    share = industries.BACK if share is None else share
    rows = of(r["id"])
    if not rows:
        return ""
    with bank.lock:
        s, all_, c = cm.process(), cm.cities(), db.conn()
        kept, sold = [], 0.0
        with c:
            for x in rows:
                at, name, paid = all_.get(f"{x['game']}:{x['city_id']}"), f"{x['k']['name'].lower()} in {x['city']}", round(industries.price(x["kind"]) * share, 2)
                full = c.execute("SELECT COUNT(*) FROM industry_sites").fetchone()[0] >= industries.MOST
                same = c.execute("SELECT 1 FROM industry_sites WHERE kind=? AND game=? AND city_id=?", (x["kind"], x["game"], x["city_id"])).fetchone()
                if full or same or not at or not industries.stands(at, x["kind"]):
                    got = round(paid * industries.BACK, 2)
                    sold += got
                    cm._line(c, "site sale", got, f"Sold the {name}, from {r['name']}", now)
                    continue
                industries.place(c, at, x["kind"], x["good"], paid, s["day"], None, now)
                kept.append(name)
            c.execute("DELETE FROM rival_sites WHERE rival_id=?", (r["id"],))
    text = f" Its {' and its '.join(kept)} {'is' if len(kept) == 1 else 'are'} yours too." if kept else ""
    return text + (f" {'Its other sites were' if kept else 'Its sites were'} sold for {cm._cur(sold)}, because the company had no place for them." if sold else "")

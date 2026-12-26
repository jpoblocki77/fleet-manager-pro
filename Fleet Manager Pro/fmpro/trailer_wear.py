"""The wear on the company's own trailers, read from the game, and repairs made to them in the game.

A trailer on the Fleet page is matched to the one hooked up in the game by its plate and game id; the first time, a
trailer of the same type that was added by hand is linked to it, otherwise it's added like a new truck is. Only the
player's own trailers count: one that comes with a freight-market, external or quick job belongs to the game.

What was last seen (the wear, whose game, and the game's clock) is kept on the trailer, so a repair made while Fleet
Manager Pro was closed is still noticed. An older save, whose clock is behind, is never taken for a repair.

shop.py repairs trailers in the company's shop and refunds what the game charges for them afterwards."""
import logging

from . import db

log = logging.getLogger("fmpro.shop")
COLS = ("wear_chassis", "wear_wheels", "wear_body")
SETTLE = 20          # seconds a new trailer must stay hooked up before it's linked or added
CONFIRM = 5          # seconds lower wear must last: the game sends zeros for a moment while a save loads
WRITE_EVERY = 5


def init():
    c = db.conn()
    have = {r[1] for r in c.execute("PRAGMA table_info(trailers)")}
    for col, decl in (("wear_chassis", "REAL DEFAULT 0"), ("wear_wheels", "REAL DEFAULT 0"), ("wear_body", "REAL DEFAULT 0"),
                      ("shop_credit", "REAL DEFAULT 0"), ("wear_user", "INTEGER"), ("wear_time", "REAL"),
                      ("wear_game", "TEXT DEFAULT ''")):
        if col not in have:
            c.execute(f"ALTER TABLE trailers ADD COLUMN {col} {decl}")
    c.commit()


def rate():
    """What the game's dealer charges for 1% of a trailer's wear (Settings)."""
    return db.setting_f("trailer_repair_cost_per_pct", 40)


def game_pct(t):
    """The wear the game shows, % summed over the chassis, wheels and body."""
    return round(sum(t.get(c) or 0 for c in COLS) * 100, 1)


def pct(t):
    """The wear still to fix: the game's, less what the company's shop has already fixed."""
    return round(max(0.0, game_pct(t) - (t.get("shop_credit") or 0)), 1)


def label(t):
    name = " ".join(x for x in (t.get("brand") or "", t.get("name") or "") if x).strip() or "trailer"
    plate = (t.get("plate") or "").strip()          # the game pads some plates with spaces
    return name + (f" ({plate})" if plate else "")


# ------------------------------------------------------------------------------------------------ which trailer
def _type_labels(body):
    from .ops import vehicle_options
    out = {body.lower()}
    for g in vehicle_options().values():
        out |= {lab.lower() for tid, lab in g.get("trailer_types", []) if tid == body}
    return out


def find(gid, plate):
    """The Fleet row of this game trailer (a sold one too, so it isn't added again), or None."""
    return db.one("SELECT * FROM trailers WHERE game_trailer_id=? AND COALESCE(plate,'')=? AND (game_trailer_id!='' OR plate!='') "
                  "AND wear_user IS NOT NULL ORDER BY status IN ('sold','returned'), id DESC LIMIT 1", (gid, plate))


def hooked(st):
    """The id of the company's own trailer hooked up now, from the dict track() keeps, or None (none, or the game's)."""
    if not st or not st.get("key"):
        return None
    row = find(st["key"][1], st["key"][2])
    return row["id"] if row and row["status"] not in ("sold", "returned") else None


def _adopt(uid, t, game, now):
    """First time this trailer is seen: link the one added by hand, or add it. Returns its row, or None."""
    gid, plate, body = t.get("id") or "", t.get("license_plate") or "", (t.get("body_type") or "").strip()
    free = db.q("SELECT * FROM trailers WHERE wear_user IS NULL AND COALESCE(game_trailer_id,'')='' "
                "AND status NOT IN ('sold','returned') ORDER BY id")
    row = next((r for r in free if plate and (r["plate"] or "").strip().lower() == plate.strip().lower()), None)
    if not row and body:
        kinds = _type_labels(body)
        same = [r for r in free if not (r["plate"] or "").strip() and (r["body_type"] or "").strip().lower() in kinds]
        row = next((r for r in same if _maker_fits(r, t)), None)
        if not row and len(same) == 1 and _runs_company(uid):   # the only one it can be, for those who add the trailers
            row = same[0]
    seen = dict(game_trailer_id=gid, plate=plate, wear_user=uid, wear_game=game, last_seen=now)
    if row:
        db.update("trailers", row["id"], **seen)
        db.notify(uid, f"🔗 The trailer hooked up in the game is your {label(dict(row, plate=plate))}. Its wear is now "
                       f"tracked, and the company shop can repair it.", "/fleet", "info")
        tid = row["id"]
    elif db.setting("auto_create_trucks") == "1":
        kind = next((lab for g in _options() for k, lab in g if k == body), body)
        name = (t.get("name") or "").strip() or kind or "Trailer"
        tid = db.insert("trailers", name=name[:64], brand=(t.get("brand") or "")[:64], body_type=kind[:64],
                        auto_detected=1, created_at=now, **seen)
        db.notify(uid, f"New trailer detected: {label({'name': name, 'brand': t.get('brand'), 'plate': plate})}", "/fleet")
    else:
        return None
    return db.one("SELECT * FROM trailers WHERE id=?", (tid,))


def _maker_fits(row, t):
    """The game's trailer is of the make on the Fleet page: another driver's trailer of the same type isn't this one."""
    make = (row["brand"] or "").strip().lower()
    return bool(make) and make in " ".join(str(t.get(k) or "") for k in ("id", "brand_id", "brand", "name")).lower()


def _runs_company(uid):
    return db.val("SELECT role FROM users WHERE id=?", (uid,)) in ("owner", "admin")


def _options():
    from .ops import vehicle_options
    return [g.get("trailer_types", []) for g in vehicle_options().values()]


# ------------------------------------------------------------------------------------------------ from the game
def track(st, uid, v, trailers, now):
    """One telemetry frame. st: a dict this driver's tracker keeps between frames."""
    t = next((x for x in trailers or [] if x.get("attached")), None)
    if not t or (v.get("on_job") and v.get("job_market") != "cargo_market"):
        st.clear()
        return
    gid, plate, clock = t.get("id") or "", t.get("license_plate") or "", v.get("game_time_abs") or 0
    if not (gid or plate) or clock <= 0:
        return
    key = (v.get("game") or "", gid, plate)
    if st.get("key") != key:
        st.clear()
        st.update(key=key, since=now)
    if now - st.get("wrote", 0) < WRITE_EVERY and "low" not in st:
        return
    row = find(gid, plate)
    if not row:
        if now - st["since"] < SETTLE:
            return
        row = _adopt(uid, t, key[0], now)
    if not row or row["status"] in ("sold", "returned"):
        st["wrote"] = now                           # not one of the company's (any more): look again in a while
        return
    wear = [min(1.0, max(0.0, float(t.get(c) or 0))) for c in COLS]
    was = [row[c] or 0 for c in COLS]
    drop = sum(was) - sum(wear)
    same_game = row["wear_user"] == uid and (row["wear_game"] or "") == key[0] and (row["wear_time"] or 0) <= clock
    if drop > 0.01 and row["wear_time"] is not None and same_game:
        if now - st.setdefault("low", now) < CONFIRM:
            return
    else:
        drop = 0
    st.pop("low", None)
    st["wrote"] = now
    c = db.conn()                                   # only the frame that changes the wear handles the repair
    done = c.execute("UPDATE trailers SET wear_chassis=?, wear_wheels=?, wear_body=?, wear=?, wear_user=?, wear_game=?, "
                     "wear_time=?, last_seen=? WHERE id=? AND COALESCE(wear_chassis,0)=? AND COALESCE(wear_wheels,0)=? "
                     "AND COALESCE(wear_body,0)=?", (*wear, max(wear), uid, key[0], clock, now, row["id"], *was)).rowcount
    c.commit()
    if not done:
        return
    if drop:
        repaired(row, round(drop * 100, 2), uid, now)
        return
    soon = db.setting_f("wear_soon_pct", 10) / 100
    if max(was) < soon <= max(wear) and pct(dict(row, **dict(zip(COLS, wear)))) >= 1 and row["status"] == "active":
        text = f"🔧 The {label(row)} trailer is {max(wear) * 100:.0f}% worn. Send it to the Repair Shop soon."
        for who in {uid} | {r["id"] for r in db.q("SELECT id FROM users WHERE role IN ('owner','admin') AND status!='removed'")}:
            db.notify(who, text, "/shop", "warning")


def repaired(row, drop, uid, now):
    """The game repaired drop % of a trailer's wear. What the shop had fixed is refunded; the rest is logged. The game
    took its price from its own bank, so the books are only charged when that save isn't linked to them."""
    from . import economy, savemoney, shop
    left = shop.absorb_trailer(row["id"], drop, uid)
    bill = round(left * rate(), 2)
    note = f"In-game trailer repair detected ({drop:.1f}% wear removed)"
    if left < drop:
        note += f". The company shop had already fixed {drop - left:.1f}%"
    db.insert("maintenance", trailer_id=row["id"], kind="repair", cost=bill, notes=note, user_id=uid, auto=1, created_at=now)
    if bill and db.setting("auto_charge_repairs") == "1" and not savemoney.repair_payer(uid):
        economy.post("repairs", -bill, f"Repair trailer {label(row)}")

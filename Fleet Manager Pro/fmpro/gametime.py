"""How much game time each truck and trailer has lived through: registrations and yearly inspections last a year of game
time, not real time (registration.py, annualinsp.py), and so does a driver's medical card (medcard.py).

Every truck and trailer has game_age, in game minutes. It grows with the in-game clock of the driver it belongs to, in
its own game: the one the truck is assigned to, or who last pulled the trailer. Ones without a driver follow the Owner's
clock. Sleeping and ferries count, since the game's clock moves; time with the game closed doesn't.

Every member has a game_age too: their own clock, in whichever game they drive. A medical exam's expires_age is the
game_age at which it runs out.

Loading an older save adds nothing until the clock passes where it had been. A clock that jumps ahead by more than JUMP,
or back by more than REWIND, is another profile: it's followed from there without adding anything.

reg_from and insp_from are the game_age at which the first registration and inspection period began: 0 for one bought
after this arrived, and below 0 for those already here, so the days they had left stay the same (backfill).
"""
import time

from . import db

DAY = 1440                         # game minutes
STEP = 10                          # written every so many game minutes
JUMP, REWIND = 14 * DAY, 30 * DAY

SCHEMA = """
CREATE TABLE IF NOT EXISTS game_clocks (
    user_id INTEGER NOT NULL REFERENCES users(id), game TEXT NOT NULL, last_min REAL NOT NULL, PRIMARY KEY (user_id, game));
"""


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    for table, cols in (("trucks", ("game_age", "reg_from", "insp_from")), ("trailers", ("game_age", "reg_from", "insp_from")),
                        ("maintenance", ("game_age",)), ("truck_permits", ("expires_age",)), ("trailer_permits", ("expires_age",)),
                        ("users", ("game_age",)), ("medical_exams", ("expires_age",))):
        have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}  # nosec B608  # fixed names
        for col in cols:
            if col not in have:
                decl = "REAL" if table in ("maintenance", "truck_permits", "trailer_permits", "medical_exams") else "REAL NOT NULL DEFAULT 0"
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")  # nosec B608  # fixed names
    c.commit()
    if not db.setting("game_time_since", ""):
        backfill()
        db.set_setting("game_time_since", str(round(time.time())))
    backfill_exams()


def backfill(now=None):
    """The change from real to game time: everyone keeps the days they had left, counted in game days from now on."""
    now = now or time.time()
    c = db.conn()
    with c:
        for table, reg, insp in (("trucks", "registration_since", "annual_insp_since"), ("trailers", "trailer_reg_since", "trailer_insp_since")):
            for col, key in (("reg_from", reg), ("insp_from", insp)):
                since = db.setting_f(key, 0) or now
                c.execute(f"UPDATE {table} SET {col}=-MAX(0, ?-MAX(COALESCE(created_at,0), ?))/60.0", (now, since))  # nosec B608  # fixed names
        for table in ("truck_permits", "trailer_permits"):
            c.execute(f"UPDATE {table} SET expires_age=(expires-?)/60.0 WHERE expires_age IS NULL", (now,))  # nosec B608  # fixed names
        c.execute("UPDATE maintenance SET game_age=(created_at-?)/60.0 WHERE game_age IS NULL", (now,))


def backfill_exams(now=None):
    """Medical exams from before 2.2.46, with a real end date: they keep the days they had left, in game days. A full
    card, sold for half a real year, becomes the full game year it is now."""
    from . import medcard
    now = now or time.time()
    c = db.conn()
    with c:
        c.execute("UPDATE medical_exams SET expires_age=COALESCE((SELECT game_age FROM users u WHERE u.id=medical_exams.user_id),0)"
                  "+ROUND((expiry_date-?)/60.0)+CASE WHEN expiry_date>? AND examiner=? AND result=? THEN ? ELSE 0 END WHERE expires_age IS NULL",
                  (now, now, medcard.CLINIC, medcard.FULL, (medcard.FULL_DAYS - 182) * DAY))


def advance(st, uid, v):
    """One telemetry frame. st: a dict this driver's tracker keeps between frames."""
    game, clock = v.get("game") or "", v.get("game_time_abs") or 0
    if not game or clock <= 0 or 0 <= clock - st.get(game, -STEP) < STEP:
        return
    st[game] = clock
    was = db.val("SELECT last_min FROM game_clocks WHERE user_id=? AND game=?", (uid, game), None)
    d = clock - was if was is not None else 0
    if -REWIND <= d < 0:
        return                                    # an older save: nothing until it's back to where it was
    c = db.conn()
    with c:
        c.execute("INSERT INTO game_clocks(user_id, game, last_min) VALUES (?,?,?) ON CONFLICT(user_id, game) DO UPDATE SET "
                  "last_min=excluded.last_min", (uid, game, clock))
        if 0 < d <= JUMP:
            boss = 1 if db.val("SELECT role FROM users WHERE id=?", (uid,), "") == "owner" else 0
            c.execute("UPDATE users SET game_age=game_age+? WHERE id=?", (d, uid))
            usual = db.setting("default_game", "ats") or "ats"
            for table, who, g in (("trucks", "assigned_user_id", "game"), ("trailers", "wear_user", "wear_game")):
                c.execute(f"UPDATE {table} SET game_age=game_age+? WHERE status NOT IN ('sold','returned') "  # nosec B608  # fixed names
                          f"AND COALESCE(NULLIF({g},''),?)=? AND ({who}=? OR (?=1 AND {who} IS NULL))", (d, usual, game, uid, boss))


def when(days):
    """'in 12 game days' / '3 game days ago'."""
    n = abs(days)
    text = f"{n:,} game day{'' if n == 1 else 's'}"
    return "today in the game" if not n else f"{text} ago" if days < 0 else f"in {text}"

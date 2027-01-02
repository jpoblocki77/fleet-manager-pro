"""What's read from a save is kept until the file changes (nextload.read_save, places, fuel_prices.finder).

    python tests/savecache_test.py
"""
import os
import random
import shutil
import sys
import tempfile
import threading

sys.dont_write_bytecode = True
sys.path[:0] = [os.path.dirname(os.path.abspath(__file__)), os.path.dirname(os.path.dirname(os.path.abspath(__file__)))]
import buyout_test as bt  # noqa: E402
from fmpro import db, fuel_prices, nextload as nl, savegame  # noqa: E402

FAILS = []


def check(ok, what):
    print(("  ok   " if ok else "  FAIL ") + what)
    if not ok:
        FAILS.append(what)


def save_text(loads, minute=100):
    """A save with these [(from city, to city, km)] offers."""
    out = [f"SiiNunit\n{{\neconomy : _nameless.1 {{\n game_time: {minute}\n}}\n"]
    for i, (a, b, km) in enumerate(loads):
        out.append(f"company : company.volatile.co{i}.{a} {{\n job_offer: 1\n job_offer[0]: _nameless.o{i}\n}}\n"
                   f'job_offer_data : _nameless.o{i} {{\n target: "co9.{b}"\n cargo: cargo.lumber\n shortest_distance_km: {km}\n}}\n')
    return "".join(out) + "}\n"


def main():
    folder = tempfile.mkdtemp(prefix="fmp-savecache-")
    path, reads, real = os.path.join(folder, "game.sii"), [], savegame.read_sii

    def put(*a, **k):
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(save_text(*a, **k))

    def counted(p, *a, **k):
        reads.append(p)
        return real(p, *a, **k)
    savegame.read_sii = counted
    try:
        bt.open_company(folder)
        put([("denver", "pueblo", 180)])
        a = nl.offers_from_save(path)
        check([(x[0]["shortest_distance_km"], x[2]) for x in a] == [("180", "denver")] and nl.offers_from_save(path) is a and len(reads) == 1, "a save that hasn't changed is read once")
        was = os.stat(path)
        put([("denver", "pueblo", 181)])
        os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns + 1_000_000))
        check(nl.offers_from_save(path)[0][0]["shortest_distance_km"] == "181" and len(reads) == 2, "a new save, even a millisecond later and just as big, is read again")
        put([("denver", "pueblo", 181), ("denver", "lamar", 300)])
        os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns + 1_000_000))
        check(len(nl.offers_from_save(path)) == 2, "so is one with the same time and another size")

        def half_written(p, *a_, **k):
            t = counted(p, *a_, **k)
            put([("denver", "pueblo", 181)] * 5)
            return t
        put([("denver", "pueblo", 90)])
        savegame.read_sii = half_written
        nl.offers_from_save(path)
        savegame.read_sii = counted
        check(len(nl.offers_from_save(path)) == 5, "a save the game wrote while it was being read isn't kept")
        n = len(reads)
        put([("denver", "pueblo", 77)], minute=5)
        ts = [threading.Thread(target=nl.offers_from_save, args=(path,)) for _ in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        check(len(reads) == n + 1, "six pages at once read it once")
        for i in range(4):
            other = os.path.join(folder, f"o{i}.sii")
            shutil.copy(path, other)
            nl.read_save(other)
        check(len(nl._read) == nl.KEEP_READ, "only the newest few are kept")
        os.remove(path)
        try:
            nl.read_save(path)
            check(False, "a save that's gone gives an error")
        except savegame.SaveError:
            check(True, "a save that's gone gives an error, not the old one")

        print("Places")
        offers = nl.offers_from_save(other)
        one = nl.places("ats", offers)
        check(nl.places("ats", offers) is one and one == nl.place_cities("ats", offers), "the places are kept too, and the same as worked out again")
        db.insert("map_places", updated_at=1, game="ats", name="Newtown", x=100.0, z=200.0)
        check("newtown" in nl.places("ats", offers)[0], "a place a driver discovers is there at once")
        rng = random.Random(4)
        spots = [(rng.uniform(-90000, 40000), rng.uniform(-50000, 60000)) for _ in range(60)] * 2 + [(0, 0), (float("nan"), 5)]
        for g in ("ats", "ets2"):
            f = fuel_prices.finder(g)
            check([f(*p) for p in spots] == [fuel_prices.state_at(g, *p) for p in spots] and fuel_prices.finder(g) is f, f"{g}: the state of a place is the same as looked up one by one")
        f = fuel_prices.finder("ats")
        db.insert("map_places", updated_at=1, game="ats", name="Denver", x=-90000.0, z=60000.0)
        check(fuel_prices.finder("ats") is not f and fuel_prices.finder("ats")(-90000, 60000) == "Colorado" == fuel_prices.state_at("ats", -90000, 60000), "and follows a new place")
    finally:
        savegame.read_sii = real
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: {FAILS}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())

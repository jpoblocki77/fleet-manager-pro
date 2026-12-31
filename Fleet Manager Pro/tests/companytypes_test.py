"""What kind of place each company is (fmpro/companytypes.py): the game's own, map mods', the pages and the owner's corrections.

    python tests/companytypes_test.py
"""
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import RES, auth, companytypes as ct, db, mapmods  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def main():
    folder = tempfile.mkdtemp(prefix="fmp-types-")
    try:
        app = bt.open_company(folder)
        c, post = bt.setup(app, "Type Freight", "TF")
        with open(os.path.join(RES, "fmpro", "cargo_list.json"), encoding="utf-8") as f:
            base = json.load(f)

        print("The game's own companies")
        check(len(ct.KINDS) == len(ct.LABELS) == len(set(ct.LABELS)), "every kind has its own name")
        for g in ("ats", "ets2"):
            unknown = [x["id"] for x in base["companies"][g] if not ct.of_id(g, x["id"])]
            check(not unknown, f"every {g.upper()} company has a type ({unknown})")
        ids = {x["id"] for x in base["companies"]["ets2"]}
        check(set(ct._BY_NAME["ets2"]) <= ids and set(ct._BY_NAME["ets2"].values()) <= set(ct.KINDS), "the ETS2 list has only real companies and kinds")
        want = {"wal_mkt": "store", "elm_whs": "warehouse", "wds_wst_whs": "scrap", "nmq_min_qrya": "quarry", "syn_che_plne": "factory",
                "bit_rd_wrk": "site", "apx_met_wrk": "factory", "gal_oil_well": "oil", "gal_oil_gst": "gas", "vp_epw_pln": "power",
                "port_la": "port", "aport_den": "airport", "aml_rail_str": "rail", "dg_wd_saw1": "sawmill", "gld_frm": "farm"}
        got = {i: ct.of_id("ats", i) for i in want}
        check(got == want, f"ATS ids are read right ({ {i: k for i, k in got.items() if k != want[i]} })")
        check(ct.of_layout("d_gen_whs6") == "warehouse" and ct.of_layout("us_gas_06") == "gas" and not ct.of_layout("d_cust_1")
              and not ct.of_layout("dlc_fr_2") and not ct.of_layout("454"), "a yard layout says it too, general and numbered ones don't")
        check(ct.of_name("Regan National Airport") == "airport" and ct.of_name("SuperMercado Soriana") == "store" and not ct.of_name("Zereva Clinical")
              and not ct.of_name("Portland Farmhouse"), "a mod company's name is read by whole words")

        print("Map mods")
        mod = os.path.join(folder, "m.scs")
        with zipfile.ZipFile(mod, "w") as z:
            z.writestr("def/company/zzz/editor/reno.sii", "SiiNunit\n{\ncompany_def : .reno {\n city: reno\n prefab: d_farm2\n}\n}\n")
            z.writestr("def/company/other_co/editor/reno.sii", "company_def : .reno {\n city: reno\n prefab: d_qry\n}\n")
            z.writestr("def/company/zzz/editor/elko.sii", b"ScsC locked")
        check(mapmods.layouts_in(mod, {"zzz"}) == {("zzz", "reno"): "d_farm2"}, "only the asked companies' readable layouts are read from a mod")
        for co, city, name, layout in (("zzz", "reno", "Zed", "d_farm2"), ("zzz", "elko", "Zed", ""), ("mod_pln", "reno", "Zed", "d_farm2")):
            db.insert("map_depots", game="ats", company_id=co, city_id=city, company=name, city=city.title(), layout=layout)
        t = ct.by_city("ats", base)
        F, P, O = (ct.KINDS.index(x) for x in ("farm", "factory", "other"))
        check(t["reno"]["Zed"] == sorted((F, P)) and t["elko"]["Zed"] == [O], "one name can be two places in a city; one nothing tells is Other")

        print("The pages")
        rows = lambda: json.loads(re.search(r"const ROWS = (.*?);", c.get("/company-finder").get_data(as_text=True)).group(1))["ats"]  # noqa: E731
        zed = lambda: sorted((r[4], ct.KINDS[r[3]]) for r in rows() if r[0] == "Zed")  # noqa: E731
        check(zed() == [("elko", "other"), ("reno", "factory"), ("reno", "farm")], f"the finder has a row for each place ({zed()})")
        page = c.get("/dispatch").get_data(as_text=True)
        cargo = json.loads(re.search(r"const CARGO = (.*?), KINDS = ", page).group(1))["ats"]
        check(all(len(cargo["depots"][x]) == len(cargo["types"][x]) for x in cargo["depots"]) and 'data-kind-for="src-co"' in page
              and 'data-kind-for="dst-co"' in page, "New contract knows each company's type, in the same order")
        city = next(x for x, cos in base["depots"]["ats"].items() if "wal_mkt" in cos)
        name = next(x["name"] for x in base["companies"]["ats"] if x["id"] == "wal_mkt")
        db.insert("contracts", title="T", game="ats", source_city="Reno", source_city_id="reno", source_company="Nobody", destination_city="X",
                  destination_city_id=city, destination_company=name, status="open", created_at=1)
        check(name + " (Store)" in c.get("/dispatch").get_data(as_text=True), "a contract shows what kind of place its company is")

        print("The owner's corrections")
        fix = lambda who=post, **k: who("/company-finder/type", dict({"game": "ats", "company": "Zed", "city_id": "reno", "was": "farm",  # noqa: E731
                                                                      "kind": "store", "where": "city"}, **k)).status_code
        check(fix() == 302 and zed() == [("elko", "other"), ("reno", "factory"), ("reno", "store")], f"only that place in that city changes ({zed()})")
        check(fix(was="store", kind="port", where="all") == 302 and zed() == [("elko", "port"), ("reno", "factory"), ("reno", "port")],
              f"or that company in every city ({zed()})")
        check(fix(was="port", kind="", where="all") == 302 and zed() == [("elko", "other"), ("reno", "factory"), ("reno", "farm")],
              "and the app can work it out again")
        check(fix(kind="castle") == 400 and fix(game="x") == 400 and fix(company="Nope") == 302 and db.val("SELECT COUNT(*) FROM company_types") == 0,
              "an unknown type or game is refused, an unknown company changes nothing")
        auth.create_user("mia", "Mia", "preview12", "admin")
        d, dpost = bt.client(app)
        dpost("/login", {"username": "mia", "password": "preview12"})
        page = d.get("/company-finder").get_data(as_text=True)
        check(fix(dpost) == 403 and 'id="cf-type"' not in page and 'id="cf-kind"' in page, "only the owner corrects types; everyone can filter by them")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print("ALL PASSED" if not FAILS else f"{len(FAILS)} FAILED: " + "; ".join(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())

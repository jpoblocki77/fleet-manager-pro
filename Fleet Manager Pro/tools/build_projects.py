"""Developer tool: which companies ship and take in the building cargo of Big Projects and the supplies of relief loads, added to fmpro/cargo_list.json.

    python tools/build_projects.py "<...>/American Truck Simulator" "<...>/Euro Truck Simulator 2"

Read from the games' own files: def/company/<company>/out/<cargo>.sii (what it ships) and /in/ (what it takes in).
Run it again after build_cargo.py, which writes the list anew.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

from depots import Archive  # noqa: E402
from fmpro import relief  # noqa: E402
from fmpro.bigprojects import CARGO  # noqa: E402

GONE = {"mcs_con_sit"}                                  # Mud Creek slide: a roadworks site the map lists but no save has


def main(folders):
    if not folders:
        sys.exit(__doc__)
    path = os.path.join(os.path.dirname(HERE), "fmpro", "cargo_list.json")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("projects", {})
    for folder in folders:
        game = "ets2" if "euro" in folder.lower() else "ats"
        want = {ids[game] for ids in (*CARGO.values(), *relief.CARGO.values()) if game in ids}
        companies = sorted(({c["id"] for c in data["companies"][game]} | {c for v in data["depots"][game].values() for c in v}) - GONE)
        found = {c: {"out": set(), "in": set()} for c in want}
        for name in sorted(os.listdir(folder)):
            if not name.endswith(".scs") or not (name == "def.scs" or name.startswith("dlc_")):
                continue
            arc = Archive(os.path.join(folder, name))
            for company in companies if arc.ok else ():
                for way in ("out", "in"):
                    for x in arc.listdir(f"def/company/{company}/{way}"):
                        if x.endswith(".sii") and x.split(".")[0] in want:          # cement.sii, or lumber_p.dlc_fr.sii
                            found[x.split(".")[0]][way].add(company)
            arc.close()
        data["projects"][game] = {c: {k: sorted(v) for k, v in w.items()} for c, w in sorted(found.items())}
        print(game, {c: (len(w["out"]), len(w["in"])) for c, w in sorted(found.items())})
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    print("written:", path)


if __name__ == "__main__":
    main(sys.argv[1:])

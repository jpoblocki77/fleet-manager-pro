"""Settings, Economy and Recruitment: every setting is there once, under its header, and saving the page as it is changes nothing.

    python tests/settings_groups_test.py
"""
import os
import re
import shutil
import sys
import tempfile
from html.parser import HTMLParser

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import buyout_test as bt  # noqa: E402
from fmpro import db  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


class Form(HTMLParser):
    """What a browser would send for a tab's form, and which group each field is in."""

    def __init__(self, tab):
        super().__init__()
        self.tab = tab
        self.on, self.sel, self.group, self.sent, self.boxes, self.where = False, None, "", {}, [], {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "section":
            self.group = a.get("id", "")
        name = a.get("name")
        if tag == "input" and name == "section" and a.get("value") == self.tab and a.get("type") == "hidden":
            self.on = not self.sent
        if not self.on:
            return
        if tag == "input" and name:
            if a.get("type") == "checkbox":
                self.boxes.append(name)
            else:
                self.sent.setdefault(name, []).append(a.get("value", ""))
            if a.get("type") == "checkbox" and "checked" in a:
                self.sent.setdefault(name, []).append("1")
            if a.get("type") != "hidden":
                self.where.setdefault(name, []).append(self.group)
        elif tag == "textarea":
            self.sent[name] = [db.setting(name, "")]
            self.where.setdefault(name, []).append(self.group)
        elif tag == "select":
            self.sel = name
            self.where.setdefault(name, []).append(self.group)
        elif tag == "option" and self.sel and ("selected" in a or self.sel not in self.sent):
            self.sent[self.sel] = [a.get("value", "")]

    def handle_endtag(self, tag):
        if tag == "select":
            self.sel = None
        elif tag == "form":
            self.on = False


def main():
    folder = tempfile.mkdtemp(prefix="fmp-eco-")
    try:
        c, post = bt.setup(bt.open_company(folder), "Eco Freight", "EF")
        for tab, units, groups, n in (("economy", "imperial", 12, 83), ("economy", "metric", 12, 83), ("recruitment", "imperial", 15, 108), ("recruitment", "metric", 15, 108)):
            say = f"{tab}, {units}"
            db.set_setting("units", units)
            page = c.get(f"/settings?tab={tab}").get_data(as_text=True)
            f = Form(tab)
            f.feed(page[page.index('<nav class="eco-jump"') - 600:])
            heads = re.findall(r'<section class="eco-group" id="([\w-]+)"><h2>(.+?)</h2>', page)
            check(len(heads) == groups and re.findall(r'<a href="#([\w-]+)">', page.split('class="eco-jump"')[1].split("</nav>")[0]) == [h for h, _t in heads], f"{say}: {groups} groups, each with a link to it")
            check(len(f.where) == n and all(len(w) == 1 and w[0] for w in f.where.values()), f"{say}: all {len(f.where)} settings are there once, in a group")
            before = {r["key"]: r["value"] for r in db.q("SELECT key, value FROM settings")}
            seen = {k: db.setting(k, "") for k in f.where}
            data = {k: v[-1] for k, v in f.sent.items() if k not in ("_csrf", "csrf", "csrf_token")}
            check(all(f"has_{b}" in data for b in f.boxes), f"{say}: every switch can be turned off")
            post("/settings", data)

            def same(a, b):
                try:
                    return abs(float(a or 0) - float(b or 0)) < 1e-9
                except ValueError:
                    return a == b
            wrong = [(k, v, db.setting(k, "")) for k, v in seen.items() if not same(v, db.setting(k, ""))]
            check(not wrong, f"{say}: saving the page as it is changes nothing {wrong or ''}")
            check(not [k for k, v in before.items() if k not in seen and k != "units" and k.endswith(("_on", "_pct", "_fee", "_xp", "_cost")) and db.setting(k, "") != v], f"{say}: nor anything on the other tabs")
        post("/settings", {"section": "economy", "has_homes_on": "1", "oo_share": "80", "maint_price_wash": "55"})
        check(db.setting("homes_on") == "0" and db.setting_f("oo_share") == 80 and db.setting_f("maint_price_wash") == 55, "and what is changed is saved")
        check('id="profit-share"' in c.get("/settings?tab=economy").get_data(as_text=True), "the link from Profit Share still finds its place")
    finally:
        db.close_all()
        shutil.rmtree(folder, ignore_errors=True)
    print(f"\n{len(FAILS)} FAILED" if FAILS else "\nALL PASSED")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())

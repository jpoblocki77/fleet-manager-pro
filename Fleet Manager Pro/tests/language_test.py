"""The language dropdown at the top of every page: signed in, signed out and during setup."""
import os
import re
import sys
import tempfile

sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.path.dirname(os.path.abspath(__file__))]
from buyout_test import open_company, setup  # noqa: E402

from fmpro import db  # noqa: E402
from fmpro.i18n import LANGS, catalog, fits  # noqa: E402

FAILS = []


def check(cond, msg):
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        FAILS.append(msg)


def tok(page):
    return re.search(r'name="csrf" value="([^"]+)"', page)[1]


def picked(page):
    m = re.search(r'id="lang-pick".*?</select>', page, re.S)
    return re.findall(r'value="(\w+)" lang="\w+" selected', m[0]) if m else None


app = open_company(tempfile.mkdtemp())
c = app.test_client()
print("Before setup")
page = c.get("/", follow_redirects=True).get_data(as_text=True)
check(picked(page) == ["en"] and all(f">{n}</option>" in page for n in LANGS.values()), "the first page has the dropdown with every language")
r = c.post("/account/language", data={"csrf": tok(page), "lang": "de", "next": "/setup"})
check(r.status_code == 302 and r.headers["Location"].endswith("/setup"), "a language can be picked before setup")
page = c.get("/", follow_redirects=True).get_data(as_text=True)
check(picked(page) == ["de"] and '<html lang="de"' in page, "and the page is in it")
setup(app, "Example Trucking", "EX")

print("Signed out")
b = app.test_client()
page = b.get("/login").get_data(as_text=True)
check(picked(page) == ["en"], "the sign-in page has the dropdown, in the company's language")
check(b.post("/account/language", data={"lang": "fr"}).status_code == 400, "refused without the security token")
check(b.post("/account/language", data={"csrf": tok(page), "lang": "xx"}).status_code == 400, "an unknown language is refused")
r = b.post("/account/language", data={"csrf": tok(page), "lang": "es", "next": "//evil.example/x"})
check("evil" not in r.headers["Location"], "it never sends anyone to another site")
page = b.get("/login").get_data(as_text=True)
check(picked(page) == ["es"] and '<html lang="es"' in page, "Spanish on the sign-in page")
b.post("/login", data={"csrf": tok(page), "username": db.val("SELECT username FROM users WHERE id=1"), "password": "secret12"})
page = b.get("/").get_data(as_text=True)
check(picked(page) == ["es"] and db.val("SELECT lang FROM users WHERE id=1") == "es", "signing in keeps it, saved for the member")

print("Signed in")
r = b.post("/account/language", data={"csrf": tok(page), "lang": "fr", "next": "/jobs?game=ats"})
check(r.headers["Location"].endswith("/jobs?game=ats"), "back to the same page, filters and all")
for u in ("/", "/jobs", "/settings", "/dispatch", "/industries", "/nope"):
    page = b.get(u, follow_redirects=True).get_data(as_text=True)
    check(picked(page) == ["fr"] and '<html lang="fr"' in page, f"{u} has the dropdown and is in French")
page = b.get("/").get_data(as_text=True)
b.post("/account/language", data={"csrf": tok(page), "lang": "en"})
db.set_setting("language", "pl")
check(picked(b.get("/").get_data(as_text=True)) == ["en"], "a member's English wins over a Polish company")
db.set_setting("language", "en")
db.ex("UPDATE users SET lang='pl' WHERE id=1")
b.post("/logout", data={"csrf": tok(page)})
check(picked(b.get("/login").get_data(as_text=True)) == ["pl"], "after signing out the sign-in page stays in their language")

print("Catalogs")
for lang in LANGS:
    bad = [k for k, v in catalog(lang).items() if not fits(k, v)]
    check(not bad, f"{lang}: no translation asks for a value the English doesn't have {bad[:3]}")

print("Text with values in it")
from fmpro.i18n import date_words, tr, translate_source  # noqa: E402
for lang in ("de", "pl", "es", "fr"):
    src = open(os.path.join(os.path.dirname(db.__file__), "templates", "retirement.html"), encoding="utf-8").read()
    check("Take money out of" not in translate_source(src, lang), f"{lang}: a pop-up whose wording depends on the case is translated")
long_ = "Buy a house: pay cash or take a mortgage, live in it, rent it out or sell it"
check(tr(long_, "de") == long_, "a short pattern never translates half of a longer sentence")
check(tr("19 days ago", "de") == "vor 19 Tagen" and tr("in 1 day", "es") == "en 1 día", "counts of days")
check(tr("Last 30 days of rain", "de") == "Last 30 days of rain", "but only a number is a count")
check(tr("No loads in the last 90 days. Sell it, or put it to work.", "fr").startswith("Aucun chargement"), "two sentences put together")
check(date_words("Wed Dec 30, 2026", "de") == "Mi Dez 30, 2026" and date_words("Wed Dec 30", "en") == "Wed Dec 30", "names of days and months")

fine = tr("Accident report #7 reviewed: you were found at fault, and $50 of the repair comes out of your bank account.", "de")
check(tr("late payment", "de") != "" and isinstance(fine, str), "a sentence with parts of its own never fails")
from fmpro.i18n import _value, catalog  # noqa: E402
check(_value(", and $50 of the repair comes out of your bank account", catalog("de"), "de").startswith(", und $50"),
      "a part of a sentence with a value in it is translated")
check(_value(" for load #5", catalog("fr"), "fr") == " pour le chargement #5", "and keeps the space in front of it")
check(tr("Bankruptcy #3: sold Volvo FH", "es") == "Quiebra #3: vendido Volvo FH", "a line in the books")

print("Texts drawn by the browser scripts")
from fmpro.i18n import _sub_literals  # noqa: E402
js = os.path.join(os.path.dirname(db.__file__), "static", "js")
for lang in ("de", "pl", "es", "fr"):
    cat = catalog(lang)
    live, fluids = (_sub_literals(open(os.path.join(js, f), encoding="utf-8").read(), cat, js=True) for f in ("live.js", "fluids.js"))
    left = [w for w in ('"Planned"', '"Oil temp"', '"Driving left"', ">No trailer.<", '"% of time"', '" off"') if w in live]
    left += [w for w in ('"Tank size"', ">Getting low<", '" at this speed"') if w in fluids]
    check(not left, f"{lang}: the cockpit and the tanks are translated {left}")
code = """if (d["Planned"] || k === "Planned") x = {"Planned": ["Planned", 1]};"""
check(_sub_literals(code, catalog("de"), js=True) == code.replace('["Planned", 1]', '["Geplant", 1]'), "names used by the code itself stay")

b.post("/login", data={})
page = b.get("/login").get_data(as_text=True)
db.ex("UPDATE users SET lang='fr' WHERE id=1")
r = b.get("/static/js/app.js?v=1&l=pl")
check("Last-Modified" not in r.headers and "ETag" not in r.headers, "a script in another language isn't answered with 'you have it already'")
for f in ("base.html", "live.html", "fluids.html", "overlay.html", "codriver.html", "telemetry.html", "income_tax.html"):
    t = open(os.path.join(os.path.dirname(db.__file__), "templates", f), encoding="utf-8").read()
    check(t.count("js') }}?v=") == t.count("js') }}?v={{ VERSION }}&amp;l={{ LANG }}"), f"{f}: each language loads its own copy of the scripts")

print("\nALL PASSED" if not FAILS else f"\n{len(FAILS)} FAILED: {FAILS}")
sys.exit(1 if FAILS else 0)

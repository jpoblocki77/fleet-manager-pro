"""Developer tool: list every piece of English the app shows, and check the translations (fmpro/lang/<lang>.json).

    python tools/i18n_extract.py            -> writes fmpro/lang/_source.json ({key: [where, ...]}) and reports, per
                                               language, how many keys are translated, missing or out of date
    python tools/i18n_extract.py --missing de   -> prints the keys German still lacks

What counts: text between HTML/Jinja tags in the templates, the placeholder/title/alt/aria-label/data-confirm/label
attributes, string literals in Jinja tags and <script> blocks that read like UI text (catalog keys "§<text>"), and in
the Python code the text of flash(), db.notify(), error=..., abort(..., "..."), raised errors and the how-to steps.
See fmpro/i18n.py for how the keys are used.
"""
import ast
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from fmpro.i18n import _EXPR, _IN_HTML, _LIT, _TOKEN, ATTRS, LANGS, attr_runs, fits, literal_is_text, norm  # noqa: E402

FM = os.path.join(ROOT, "fmpro")
LANG_DIR = os.path.join(FM, "lang")


def _key(run):
    k = norm(_EXPR.sub(lambda _m, c=iter(range(1000)): "{%d}" % next(c), run))
    return k if re.search(r"[A-Za-z]{2}", re.sub(r"\{\d+\}", "", k)) else None


_CODEISH = re.compile(r"(^[.#\[/]|\.html$|\.js$|\.css$|^https?:|=>|[;{}]|\b(?:function|return|var|let|const)\b|^[\w-]+$(?<=[a-z0-9_-]))")


# a short lowercase text with one of these is a list of CSS classes or tags, not a label ("active leases" is one)
_CLASSES = re.compile(r"\b(btn|badge|card|sm|muted|small|pos|neg|grid|ghost|flush|px|flash|h2|h3|hidden|absolute|step|warn|navy)\b|-(?=\w+ )|\.\d")


def _ui_literal(s, before, after, js=False):
    """Does a string literal in code read like text a person sees?"""
    t = s.strip()
    if len(t) < 2 or not re.search(r"[A-Za-z]{2}", t) or "\\n" in t or t.startswith("<") or '="' in t:
        return False                           # SVG icon paths, HTML snippets with attributes
    if not literal_is_text(before, after, js):
        return False
    if re.search(r"%[-\d.]*[a-zA-Z]|\$\{|\|\||\n|=>", t):
        return False                           # format strings, JavaScript code
    if "_" in t and " " not in t:
        return False
    if " " not in t and not re.match(r"^[A-Z][a-z]", t):
        return False                           # 'ok', 'warn', 'selected', 'btn primary' (no capital) aren't text
    if re.search(r"^[.#\[/]|\.html|\.js\b|\.css\b|https?:|=>|\bfunction\b|\breturn\b|\bdocument\.|\bwindow\.", t):
        return False
    if re.fullmatch(r"[a-z0-9 ,-]+", t) and _CLASSES.search(t):
        return False                           # class lists like 'btn sm ghost'
    return True


def _literals(code, where, out, js=False):
    for m in _LIT.finditer(code):
        s = m.group("s")
        if "\\" in s and not re.search(r"\\[\\'\"]", s):
            continue
        s2 = s.replace("\\'", "'").replace('\\"', '"')
        if js and re.search(r"<\w[^>]*>", s2):      # HTML in a script: the text between its tags (i18n._sub_literals)
            for x in _IN_HTML.findall(s2):
                if not re.search(r"[={}$]", x):
                    out.setdefault("§" + x, []).append(where)
            continue
        if _ui_literal(s2, code[max(0, m.start() - 12):m.start()], code[m.end():m.end() + 6], js):
            out.setdefault("§" + s2, []).append(where)


def from_templates(out):
    tdir = os.path.join(FM, "templates")
    for f in sorted(os.listdir(tdir)):
        if not f.endswith(".html"):
            continue
        src = open(os.path.join(tdir, f), encoding="utf-8").read()
        where = f"templates/{f}"

        def text(run):
            k = _key(run)
            if k:
                out.setdefault(k, []).append(where)
            for e in _EXPR.findall(run):
                _literals(e, where, out)
        pos = 0
        for m in _TOKEN.finditer(src):
            if m.start() > pos:
                text(src[pos:m.start()])
            kind, tok = m.lastgroup, m.group(0)
            if kind in ("tag", "script", "exprhtml"):
                _literals(tok, where, out, js=kind == "script")
            elif kind == "html":
                for am in re.finditer(r"""\b(%s)=(["'])(.*?)\2""" % "|".join(re.escape(a) for a in ATTRS), tok, re.S):
                    for x in attr_runs(am.group(3)):
                        if not x.startswith("{%"):
                            text(x)
                for e in _EXPR.findall(tok):
                    _literals(e, where, out)
            pos = m.end()
        text(src[pos:])
    jdir = os.path.join(FM, "static", "js")
    for f in sorted(os.listdir(jdir)):
        if f.endswith(".js"):
            _literals(open(os.path.join(jdir, f), encoding="utf-8").read(), f"static/js/{f}", out, js=True)


def _fstring_key(node):
    """'Loan approved at {0}%' from f"Loan approved at {rate:g}%"; a plain string as it is."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return norm(node.value)
    if isinstance(node, ast.JoinedStr):
        parts, n = [], 0
        for v in node.values:
            if isinstance(v, ast.Constant):
                parts.append(v.value)
            else:
                parts.append("{%d}" % n)
                n += 1
        return norm("".join(parts))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _fstring_key(node.left), _fstring_key(node.right)
        if a and b:
            return norm(a + " " + b) if not a.endswith(" ") else norm(a + b)
        return a or b
    if isinstance(node, ast.IfExp):
        return None
    return None


ERR_NAMES = {"error", "err", "msg", "message", "problem", "reason", "detail", "note", "hint"}
ERRORS = {"ValueError", "SaveError", "RuntimeError", "PermissionError", "RestError", "InsuranceError"}


def from_python(out):
    for f in sorted(os.listdir(FM)):
        if not f.endswith(".py") or f.startswith("_embedded"):
            continue
        tree = ast.parse(open(os.path.join(FM, f), encoding="utf-8").read())
        where = f"{f}"

        def add(node):
            k = _fstring_key(node) if node is not None else None
            if k and re.search(r"[A-Za-z]{2}", re.sub(r"\{\d+\}", "", k)) and " " in k and not re.match(r"[a-z]", k)                     and not re.search(r"HTTP/\d", k):                 # a protocol message (UPnP), not UI text
                out.setdefault(k, []).append(where)
            if isinstance(node, ast.IfExp):
                add(node.body)
                add(node.orelse)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
                if fn == "_t" and node.args:       # marked answer text (the Discord bot): labels and lowercase too
                    for a in (node.args[0].body, node.args[0].orelse) if isinstance(node.args[0], ast.IfExp) else (node.args[0],):
                        k = _fstring_key(a)
                        if k and re.search(r"[A-Za-z]{2}", re.sub(r"\{\d+\}", "", k)):
                            out.setdefault(k if " " in k else "@" + k, []).append(where)
                    if isinstance(node.args[0], ast.BoolOp):
                        for a in node.args[0].values:
                            add(a)
                elif fn == "flash" and node.args:
                    add(node.args[0])
                elif fn == "notify" and len(node.args) >= 2:
                    add(node.args[1])
                elif fn == "abort" and len(node.args) >= 2:
                    add(node.args[1])
                elif fn in ERRORS and node.args:
                    add(node.args[0])
                elif fn == "render_template":
                    for kw in node.keywords:
                        if kw.arg in ERR_NAMES:
                            add(kw.value)
                for kw in node.keywords:
                    if kw.arg in ("error", "err", "detail", "message", "content"):
                        add(kw.value)
            elif isinstance(node, ast.Assign):
                for tg in node.targets:
                    name = tg.id if isinstance(tg, ast.Name) else (
                        tg.slice.value if isinstance(tg, ast.Subscript) and isinstance(tg.slice, ast.Constant) else None)
                    if name in ERR_NAMES or name in ("err", "error"):
                        add(node.value)
            elif isinstance(node, ast.Dict) and f == "discord_bot.py":   # slash command and option descriptions
                for k_, v in zip(node.keys, node.values):
                    if isinstance(k_, ast.Constant) and k_.value == "description" and isinstance(v, ast.Constant):
                        out.setdefault(norm(v.value), []).append(where)
            elif isinstance(node, ast.Dict) and f in ("howto.py",):
                for v in node.values:
                    for s in ast.walk(v):
                        if isinstance(s, ast.Constant) and isinstance(s.value, str) and " " in s.value:
                            add(s)
            elif isinstance(node, ast.Return) and f in ("credit.py", "fleetplus.py", "customers.py", "move.py"):
                pass
        if f == "howto.py":
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "TITLE" for t in node.targets):
                    add(node.value)


# the status badges (_macros.html status(): "in_progress" shows as "in progress", translated with |trw)
STATUSES = ("abandoned accepted active assigned available bought cancelled completed declined delivered done ended "
            "expired going idle in_progress interview leased maintenance matured maybe offer on_leave open paid pending "
            "pending_review rejected removed renewed repaired replaced returned scheduled sold staged suspended undone "
            "valid inactive approved held installed missing").split()


_LABEL = re.compile(r"^[A-Z][A-Za-z0-9'’&.,()%+\- ]*[A-Za-z.)%]$")
# shown title-cased or as they are (expense categories, maintenance kinds, months and days in dates)
EXTRA_LABELS = ["Fuel", "Adblue", "Tolls", "Fines", "Repairs", "Maintenance", "Tyres", "Cargo Damage", "Late Delivery",
                "Food", "Shower", "Parking", "Permits", "Insurance", "Office", "Garage Upkeep", "Truck Purchase",
                "Trailer Purchase", "Other", "Payroll", "Loan", "Lease", "Ferry", "Train",
                "service", "repair", "tyres", "inspection", "upgrade", "wash", "capital", "mpg",
                "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
                "January", "February", "March", "April", "June", "July", "August", "September", "October", "November",
                "December", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun", "Monday", "Tuesday", "Wednesday", "Thursday",
                "Friday", "Saturday", "Sunday"]


def _label_key(s, out, where):
    s = s.strip()
    if "{" in s:
        s = re.sub(r"\{[a-z_]*(:[^}]*)?\}", "{0}", s, count=1)
        s = re.sub(r"\{[a-z_]*(:[^}]*)?\}", "{1}", s, count=1)
    if not s or len(s) > 90 or "/" in s or "\\" in s or re.search(r"\b[A-Z]{3,}\b.*\b[A-Z]{3,}\b", s):
        return
    if re.fullmatch(r"[A-Z0-9]+s?", s) or re.search(r"\w\.\w|\.(bat|txt|exe|json|zip)$|\(\w+\.", s):
        return                                 # DISSOLVE (a word to type), ATS, SQL, file names
    if " " in s:
        out.setdefault(norm(s), []).append(where)
    else:
        out.setdefault("@" + s, []).append(where)


def from_constants(out):
    """Labels in the code's constant tables (roles, ranks, regions, plan names, overlay fields, ...)."""
    for f in sorted(os.listdir(FM)):
        if not f.endswith(".py") or f.startswith("_embedded") or f in ("i18n.py", "db.py", "logs.py", "tracelog.py"):
            continue
        tree = ast.parse(open(os.path.join(FM, f), encoding="utf-8").read())
        for node in tree.body:
            if not isinstance(node, ast.Assign) or not all(isinstance(t, ast.Name) and t.id.isupper() for t in node.targets):
                continue
            for s in ast.walk(node.value):
                if isinstance(s, ast.Constant) and isinstance(s.value, str) and (_LABEL.match(s.value.strip()) or (
                        "{" in s.value and s.value[:1].isupper() and len(s.value) < 90)):
                    _label_key(s.value, out, f"{f} (label)")
    for s in EXTRA_LABELS:
        _label_key(s, out, "labels")


def collect():
    out = {}
    from_templates(out)
    from_python(out)
    from_constants(out)
    for s in STATUSES:
        out.setdefault(s.replace("_", " "), []).append("templates/_macros.html (status)")
    return out


def main():
    src = collect()
    os.makedirs(LANG_DIR, exist_ok=True)
    with open(os.path.join(LANG_DIR, "_source.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump({k: sorted(set(v)) for k, v in sorted(src.items())}, f, ensure_ascii=False, indent=0)
    words = sum(len(re.sub(r"\{\d+\}", "", k).split()) for k in src)
    print(f"{len(src)} pieces of English ({words:,} words)")
    for lang in LANGS:
        if lang == "en":
            continue
        p = os.path.join(LANG_DIR, f"{lang}.json")
        cat = json.load(open(p, encoding="utf-8")) if os.path.isfile(p) else {}
        missing = [k for k in src if k not in cat]
        stale = [k for k in cat if k not in src]
        bad = [k for k, v in cat.items() if not fits(k, v) or "{{" in v or "{%" in v or "%}" in v]
        print(f"{lang}: {len(src) - len(missing)} translated, {len(missing)} missing, {len(stale)} no longer used, {len(bad)} broken")
        for k in bad[:20]:
            print("   broken:", k[:80], "->", cat[k][:80])
        if len(sys.argv) > 2 and sys.argv[1] == "--missing" and sys.argv[2] == lang:
            for k in missing:
                print("   ", k)


if __name__ == "__main__":
    main()

"""Languages: English, German, Polish, Spanish and French, chosen per member (the dropdown at the top, or My Profile) with a company default (Settings > Company).

The pages stay written in English. A page is translated once per language when it's first loaded: the template's text
(between HTML tags and Jinja tags), a few attributes (placeholder, title, alt, aria-label, data-confirm) and marked
string literals are looked up in fmpro/lang/<lang>.json and swapped before Jinja compiles it, so translating costs
nothing per request. Text from Python (flash messages, how-to steps, errors, notifications) goes through tr() when it's
printed: an exact match, or a pattern for text with values in it ("Loan approved at {0}%").

Catalog keys are the English text with whitespace collapsed and each {{ ... }} expression replaced by {0}, {1}, ...;
string literals inside Jinja tags and <script> blocks are only translated when the catalog has them under "§<text>".
Anything missing stays English. tools/i18n_extract.py lists what there is to translate and what's missing.
"""
import json
import os
import re
import threading

from flask.templating import Environment
from markupsafe import Markup

LANGS = {"en": "English", "de": "Deutsch", "pl": "Polski", "es": "Español", "fr": "Français"}
HTML_LANG = {"en": "en", "de": "de", "pl": "pl", "es": "es", "fr": "fr"}
PATTERN_MAX = 500      # longer text skips the sentences-with-values search: no UI sentence is that long, and the search
                       # slows down sharply on long text built to look like one ("loads · loads · ...")
HERE = os.path.dirname(os.path.abspath(__file__))
_cats, _pats = {}, {}
_lock = threading.Lock()
ATTRS = ("placeholder", "title", "alt", "aria-label", "data-confirm", "data-tip", "label")

# --------------------------------------------------------------------------------------------- catalogs
def catalog(lang):
    """{english: translation} for a language ({} for English or a missing file)."""
    if lang not in LANGS or lang == "en":
        return {}
    if lang not in _cats:
        with _lock:
            if lang not in _cats:
                cat = {}
                for d in (os.path.join(HERE, "lang"),):
                    p = os.path.join(d, f"{lang}.json")
                    if os.path.isfile(p):
                        with open(p, encoding="utf-8") as f:
                            cat.update({k: v for k, v in json.load(f).items() if isinstance(v, str) and v.strip()})
                _cats[lang] = cat
    return _cats[lang]


def _placeholders(s):
    return sorted(set(re.findall(r"\{\d+\}", s)))


def fits(key, tx):
    """A translation may leave a value out (the English plural "s" in "{0} job{1}") but never bring in one the key
    doesn't have."""
    return set(_placeholders(tx)) <= set(_placeholders(key))


class _Shape:
    """A key with values in it ("{0} loads · {1} {2}"), matched by finding its fixed pieces in order: one pass over
    the text, so no text can make it slow (a regex with several .*? backtracks through every way of splitting)."""
    __slots__ = ("lits", "slots", "kept", "short", "label", "count")

    def __init__(self, key, tx):
        parts = re.split(r"(\{\d+\})", key)
        self.lits, self.slots, self.kept = parts[0::2], parts[1::2], set(_placeholders(tx))
        self.short = len(_own_words(key)) <= 2           # little text of its own: only plain values fit
        self.label = key.endswith(": {0}")               # "Night school: {0}": a name after a colon may be a bit longer
        self.count = bool(_COUNT.fullmatch(key))         # "{0} days": a number, not "Last 30 days"

    def match(self, text):
        """{"{0}": value, ...} or None. Values are as short as they can be, left to right (adjacent values: the
        earlier ones empty); a value the translation leaves out may only be a plural ending ("s", "es")."""
        head, tail = self.lits[0], self.lits[-1]
        end = len(text) - len(tail)
        if not text.startswith(head) or not text.endswith(tail) or end < len(head):
            return None
        pos, vals = len(head), {}
        for i, slot in enumerate(self.slots):
            nxt = self.lits[i + 1]
            if i == len(self.slots) - 1:
                val, pos = text[pos:end], end
            elif not nxt:
                val = ""
            else:
                j = text.find(nxt, pos, end)
                if j < 0:
                    return None
                val, pos = text[pos:j], j + len(nxt)
            if (slot in vals and vals[slot] != val) or (slot not in self.kept and not _ENDING.fullmatch(val)):
                return None
            vals[slot] = val
        if self.count and not all(re.fullmatch(r"[\d.,]+", v) for v in vals.values()):
            return None
        if self.short and not all(len(v.split()) <= 7 if self.label else _plain_value(v) for v in vals.values()):
            return None
        return vals


_MONTH = re.compile(r"(?:January|February|March|April|May|June|July|August|September|October|November|December) \d{4}")
_COUNT = re.compile(r"(?:in )?\{0\} (?:game )?(?:minute|hour|day|week|month|year)s?(?: ago)?")
_ENDING = re.compile(r"[^\W\d_]{0,3}")


_SMALL = set("a an and as at by for from in is it its of on or per the to until vs with".split())


def _own_words(key):
    return set(re.findall(r"[^\W\d_]+", re.sub(r"\{\d+\}", " ", key).lower())) - _SMALL


def _too_general(key):
    """"{0} in {1}" would match half the sentences there are: fine as a template's own text, never as a pattern."""
    return not _own_words(key)


def _plain_value(val):
    """"Buy {0}" is for a name or an amount, not for the rest of a sentence ("Buy a house: pay cash or ...")."""
    words = val.split()
    return len(words) <= 5 and not (words and words[0] in _SMALL) and not val.endswith("?")


def _patterns(lang):
    """Keys with values in them, indexed by their first word (so only a few are tried per string)."""
    if lang not in _pats:
        idx = {}
        for k, v in catalog(lang).items():
            if "{0}" not in k or k.startswith("§") or not fits(k, v) or _too_general(k):
                continue
            first = (re.match(r"[^\W\d_]+", k) or [""])[0]
            idx.setdefault(first, []).append((len(re.sub(r"\{\d+\}", "", k)), _Shape(k, v), v))
        for rows in idx.values():        # the most specific key first: "{0} {1} loaded" before "{0} load{1}"
            rows.sort(key=lambda r: -r[0])
        _pats[lang] = {first: [(shape, v) for _, shape, v in rows] for first, rows in idx.items()}
    return _pats[lang]


def norm(s):
    return " ".join((s or "").split())


def tr(text, lang=None):
    """Translate a runtime string (flash, error, how-to step, notification). Unknown text comes back unchanged."""
    if not isinstance(text, str) or isinstance(text, Markup) or not text.strip():
        return text
    lang = lang or current()
    if lang == "en":
        return text
    if "\n" in text.strip():                          # a summary: line by line
        return "\n".join(tr(line, lang) for line in text.split("\n"))
    cat = catalog(lang)
    key = norm(text)
    hit = cat.get(key)
    if hit is not None:
        return hit
    if len(key) < 6 or len(key) > PATTERN_MAX or not re.search(r"[A-Za-z]{2}", key):
        return text                              # long text (a member's post, a bio) is never a sentence with values
    if _MONTH.fullmatch(key):
        return date_words(key, lang)
    first = (re.match(r"[^\W\d_]+", key) or [""])[0]
    idx = _patterns(lang)
    for shape, v in [*idx.get(first, ()), *(idx.get("", ()) if first else ())]:   # and keys that start with a value
        vals = shape.match(key)
        if vals is not None:
            return re.sub(r"\{\d+\}", lambda x: _value(vals.get(x.group(0), ""), cat, lang), v)
    return _pieces(key, lang) if len(key) > 25 else text


_DATE = re.compile(r"\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|"
                   r"Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec|January|February|March|April|June|July|August|"
                   r"September|October|November|December|at)\b")


def date_words(text, lang=None):
    """The names of months and days in a date the app wrote ("Dec 05, 2026")."""
    cat = catalog(lang or current())
    return _DATE.sub(lambda m: cat.get("@" + m.group(0), m.group(0)), text) if cat else text


def _pieces(text, lang):
    """Text put together from whole sentences: translated only when every one of them can be, never half."""
    for cut in (r"(?<=[.!?]) (?=[A-Z])", r"(?<=;) "):
        parts = re.split(cut, text)
        if len(parts) > 1:
            done = [tr(p, lang) for p in parts]
            if all(d != p or not re.search(r"[A-Za-z]{2}", p) for d, p in zip(done, parts)):
                return " ".join(done)
    return text


def _value(val, cat, lang):
    """A value inside a sentence: a word the app knows, a count ("19 days" in "19 days ago"), or a part of the sentence
    with values of its own (", and $50 of the repair comes out of your bank account"). The spaces round it stay."""
    key = norm(val)
    hit = cat.get(key)
    if hit is None and (re.match(r"(in )?\d[\d.,]* [a-z]", key) or _MONTH.fullmatch(key) or len(key.split()) > 2):
        hit = tr(key, lang)
    if not hit or hit == key:
        return val
    return val[:len(val) - len(val.lstrip())] + hit + val[len(val.rstrip()):]


def tr_word(text, lang=None):
    """A status or label of one word too ("delivered", "in progress"): exact matches only."""
    if not isinstance(text, str) or isinstance(text, Markup):
        return text
    lang = lang or current()
    if lang == "en":
        return text
    cat = catalog(lang)
    return cat.get(norm(text)) or cat.get("@" + norm(text)) or text


def t(text, lang=None):
    """tr() for Python code that builds text (Discord answers, e-mails): an alias that reads better there."""
    return tr(text, lang)


# --------------------------------------------------------------------------------------------- the language in use
def current():
    """The language of the page being drawn: the member's own, else the company default, else English."""
    try:
        from flask import g, has_request_context
        if not has_request_context():
            return "en"
        lang = getattr(g, "lang", None)
        if lang is None:
            lang = g.lang = _pick()
        return lang
    except Exception:  # noqa: BLE001  # never stop a page over a language
        return "en"


def _pick():
    from . import db
    from .auth import user
    u = user()
    if u:
        lang = u.get("lang") or ""
    else:                                       # signed out: what this browser picked on the sign-in page
        from flask import session
        lang = session.get("lang") or ""
    if lang not in LANGS:
        lang = db.setting("language", "en") or "en"
    return lang if lang in LANGS else "en"


def company_lang():
    from . import db
    lang = db.setting("language", "en") or "en"
    return lang if lang in LANGS else "en"


# --------------------------------------------------------------------------------------------- template sources
_TOKEN = re.compile(r"""
    (?P<comment>\{\#.*?\#\})
  | (?P<raw>\{%-?\s*raw\s*-?%\}.*?\{%-?\s*endraw\s*-?%\})
  | (?P<tag>\{%.*?%\})
  | (?P<exprhtml>\{\{(?:(?!\}\}).)*<[A-Za-z/](?:(?!\}\}).)*\}\})   # an expression with HTML in it: one piece
  | (?P<script><script\b[^>]*>.*?</script\s*>)
  | (?P<style><style\b[^>]*>.*?</style\s*>)
  | (?P<html><[A-Za-z/!](?:[^>"'{]|"[^"]*"|'[^']*'|\{\{.*?\}\}|\{%.*?%\}|\{(?![{%]))*>)
""", re.S | re.X)
_EXPR = re.compile(r"\{\{.*?\}\}", re.S)
_LIT = re.compile(r"""(?P<q>['"])(?P<s>(?:\\.|(?!(?P=q))[^\n])*?)(?P=q)""", re.S)


_CODE_BEFORE = re.compile(r"(==|!=|\bin|\bnot in|\bis|\[)\s*$")
# in the browser scripts d["x"] is code too, but the first word of a list, ["Planned", ...], is text
_JS_BEFORE = re.compile(r"(==|!=|\bin|[\w)\]]\[)\s*$")
_JS_AFTER = re.compile(r"\s*(:|==|!=|\bin\b)")
_CODE_AFTER = re.compile(r"\s*(:(?!=)|\]|==|!=|\bin\b)")


def literal_is_text(before, after, js=False):
    """A literal compared against or used as a key ('x' == y, d['x'], {'x': ...}) is code: never translated."""
    if re.search(r"[^?]\?\s*$|\+\s*$" if js else r"[^?]\?\s*$", before):     # JavaScript's  x ? "this" : "that"
        after = after.replace(":", "", 1)
    if js:
        return not _JS_BEFORE.search(before) and not _JS_AFTER.match(after)
    return not _CODE_BEFORE.search(before) and not _CODE_AFTER.match(after)


_IN_HTML = re.compile(r"(?<=>)[^<>]*[A-Za-z]{2}[^<>]*(?=<|$)")


def _sub_literals(code, cat, js=False):
    """Swap string literals that the catalog marks with "§" (Jinja expressions, JavaScript)."""
    def one(m):
        s = m.group("s")
        plain = s.replace("\\'", "'").replace('\\"', '"')
        if js:
            plain = plain.replace("\\n", "\n")
        if "\\" in plain:
            return m.group(0)
        tx = cat.get("§" + plain)
        if tx is None and js and "<" in plain:     # '<p class="muted">No trailer.</p>': the text between its tags
            tx = _IN_HTML.sub(lambda h: cat.get("§" + h.group(0), h.group(0)), plain)
            tx = tx if tx != plain else None
        if tx is None or not literal_is_text(code[max(0, m.start() - 12):m.start()], code[m.end():m.end() + 6], js):
            return m.group(0)
        q = m.group("q")
        return q + tx.replace("\\", "\\\\").replace(q, "\\" + q).replace("\n", "\\n") + q
    return _LIT.sub(one, code)


def _sub_text(run, cat):
    """A run of text between tags: translate the trimmed text, keeping its {{ }} expressions and surrounding space."""
    if not run.strip():
        return run
    exprs = _EXPR.findall(run)
    key_src = _EXPR.sub(lambda _m, c=iter(range(1000)): "{%d}" % next(c), run)
    key = norm(key_src)
    tx = cat.get(key) if re.search(r"[A-Za-z]{2}", re.sub(r"\{\d+\}", "", key)) else None
    if tx is None or not fits(key, tx):
        return _EXPR.sub(lambda m: _sub_literals(m.group(0), cat), run)
    lead = run[:len(run) - len(run.lstrip())]
    trail = run[len(run.rstrip()):]
    out = re.sub(r"\{(\d+)\}", lambda m: _sub_literals(exprs[int(m.group(1))], cat), tx)
    return lead + out + trail


_ATTR = re.compile(r"""(?P<name>[A-Za-z_:][\w:.-]*)=(?P<q>["'])(?P<val>.*?)(?P=q)|(?P<expr>\{\{.*?\}\})""", re.S)


def _keep(expr):
    """{{ x }} -> {{ (x)|e }}: escaped Markup, which finalize() leaves alone, so a value a form sends back
    (<option value="{{ c }}">) is never swapped for its translation."""
    m = re.fullmatch(r"\{\{(-?)(.*?)(-?)\}\}", expr, re.S)
    return "{{%s (%s)|e %s}}" % (m.group(1), m.group(2).strip(), m.group(3)) if m and m.group(2).strip() else expr


def attr_runs(val):
    """An attribute's value split at its {% %} tags: each piece of text between them is a key of its own."""
    return [x for x in re.split(r"(\{%.*?%\})", val, flags=re.S) if x]


def _sub_attrs(tag, cat):
    """A tag: its text attributes (title, placeholder...) translated; every other attribute's values kept as they are."""
    def one(m):
        if m.group("expr"):
            return _sub_literals(m.group("expr"), cat)
        name, q, val = m.group("name"), m.group("q"), m.group("val")
        if name in ATTRS:
            return f"{name}={q}" + "".join(_sub_literals(x, cat) if x.startswith("{%") else _sub_text(x, cat)
                                           for x in attr_runs(val)) + q
        return f"{name}={q}" + _EXPR.sub(lambda e: _keep(_sub_literals(e.group(0), cat)), val) + q
    return _ATTR.sub(one, tag)


def translate_source(src, lang):
    """A template's source with its English text swapped for the language's (unchanged for English)."""
    cat = catalog(lang)
    if not cat:
        return src
    out, pos = [], 0
    for m in _TOKEN.finditer(src):
        if m.start() > pos:
            out.append(_sub_text(src[pos:m.start()], cat))
        kind, tok = m.lastgroup, m.group(0)
        if kind in ("tag", "exprhtml"):
            tok = _sub_literals(tok, cat)
        elif kind == "script":                     # values a script gets are data: never swapped by finalize()
            tok = _EXPR.sub(lambda e: _keep(e.group(0)), _sub_literals(tok, cat, js=True))
        elif kind == "html":
            tok = _sub_attrs(tok, cat)
        out.append(tok)
        pos = m.end()
    out.append(_sub_text(src[pos:], cat))
    return "".join(out)


class _LangLoader:
    """Wraps the app's loader: "de:base.html" is base.html translated to German."""

    def __init__(self, base):
        self.base = base

    def get_source(self, environment, template):
        lang, _, name = template.partition(":") if ":" in template and template.split(":", 1)[0] in LANGS else ("en", "", template)
        src, filename, uptodate = self.base.get_source(environment, name)
        return (translate_source(src, lang) if lang != "en" else src), filename, uptodate

    def list_templates(self):
        return self.base.list_templates()

    def load(self, environment, name, globals=None):
        from jinja2.loaders import BaseLoader
        return BaseLoader.load(self, environment, name, globals)


class I18nEnvironment(Environment):
    """Flask's Jinja environment, picking the translated copy of each template for the page's language."""

    def get_template(self, name, parent=None, globals=None):
        if isinstance(name, str) and ":" not in name:
            lang = current()
            if lang != "en":
                name = f"{lang}:{name}"
        return super().get_template(name, parent, globals)

    def join_path(self, template, parent):
        return template

    def _load_template(self, name, globals):
        if not isinstance(self.loader, _LangLoader):
            self.loader = _LangLoader(self.loader)
        return super()._load_template(name, globals)


def finalize(value):
    """Every {{ }} output: a plain string of UI text (a flash, a how-to step, an error) is translated. Only text of
    two words or more, so a name or a value someone typed ("Owner", "Fleet") is never changed in a form."""
    if isinstance(value, str) and not isinstance(value, Markup):
        v = value.strip()
        if " " in v:
            return tr(value)
        if v and current() != "en":                    # one word: only the app's own labels ("@Owner", "@Fuel")
            cat = catalog(current())                   # and statuses ("delivered", "urgent"), always lower case
            return cat.get("@" + v) or (cat.get(v) if v.islower() else None) or value
    return value


def install(app):
    """Hook languages into the app (call before anything touches app.jinja_env)."""
    app.jinja_environment = I18nEnvironment
    app.jinja_options = {**app.jinja_options, "finalize": finalize}

    @app.before_request
    def _lang():
        from flask import g
        g.pop("lang", None)

    @app.context_processor
    def _ctx():
        lang = current()
        return {"LANG": lang, "LANGS": LANGS, "HTML_LANG": HTML_LANG.get(lang, "en"), "tr": tr}

    app.add_template_filter(tr, "tr")
    app.add_template_filter(tr_word, "trw")

    @app.after_request
    def _static_js(resp):
        """The browser scripts: their marked UI strings too (a different copy per language)."""
        from flask import request
        try:
            if request.path.startswith("/static/js/") and resp.status_code == 200 and current() != "en":
                cat = catalog(current())
                resp.direct_passthrough = False
                body = resp.get_data(as_text=True)
                resp.set_data(_sub_literals(body, cat, js=True))
                resp.headers["Cache-Control"] = "no-cache"
                resp.headers["Vary"] = "Cookie"
                resp.headers.pop("ETag", None)      # or the browser keeps the language it had before
                resp.headers.pop("Last-Modified", None)
        except Exception:  # noqa: BLE001  # nosec B110  # the English script is better than none
            pass
        return resp

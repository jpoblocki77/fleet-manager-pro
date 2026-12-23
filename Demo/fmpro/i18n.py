"""Languages: English, German and Polish, chosen per member (My Profile) with a company default (Settings > Company).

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

LANGS = {"en": "English", "de": "Deutsch", "pl": "Polski"}
HTML_LANG = {"en": "en", "de": "de", "pl": "pl"}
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
    __slots__ = ("lits", "slots", "kept")

    def __init__(self, key, tx):
        parts = re.split(r"(\{\d+\})", key)
        self.lits, self.slots, self.kept = parts[0::2], parts[1::2], set(_placeholders(tx))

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
        return vals


_ENDING = re.compile(r"[^\W\d_]{0,3}")


def _patterns(lang):
    """Keys with values in them, indexed by their first word (so only a few are tried per string)."""
    if lang not in _pats:
        idx = {}
        for k, v in catalog(lang).items():
            if "{0}" not in k or k.startswith("§") or not fits(k, v):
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
    cat = catalog(lang)
    key = norm(text)
    hit = cat.get(key)
    if hit is not None:
        return hit
    if len(key) < 6 or len(key) > PATTERN_MAX or not re.search(r"[A-Za-z]{2}", key):
        return text                              # long text (a member's post, a bio) is never a sentence with values
    first = (re.match(r"[^\W\d_]+", key) or [""])[0]
    idx = _patterns(lang)
    for shape, v in [*idx.get(first, ()), *(idx.get("", ()) if first else ())]:   # and keys that start with a value
        vals = shape.match(key)
        if vals is not None:
            return re.sub(r"\{\d+\}", lambda x: cat.get(norm(vals.get(x.group(0), "")), vals.get(x.group(0), "")), v)
    return text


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
    lang = (u.get("lang") if u else "") or ""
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
_LIT = re.compile(r"""(?P<q>['"])(?P<s>(?:\\.|(?!(?P=q)).)*?)(?P=q)""", re.S)


_CODE_BEFORE = re.compile(r"(==|!=|\bin|\bnot in|\bis|\[)\s*$")
_CODE_AFTER = re.compile(r"\s*(:(?!=)|\]|==|!=|\bin\b)")


def literal_is_text(before, after):
    """A literal compared against or used as a key ('x' == y, d['x'], {'x': ...}) is code: never translated."""
    return not _CODE_BEFORE.search(before) and not _CODE_AFTER.match(after)


def _sub_literals(code, cat):
    """Swap string literals that the catalog marks with "§" (Jinja expressions, JavaScript)."""
    def one(m):
        s = m.group("s")
        if "\\" in s and not re.search(r"\\[\\'\"]", s):
            return m.group(0)
        tx = cat.get("§" + s.replace("\\'", "'").replace('\\"', '"'))
        if tx is None or not literal_is_text(code[max(0, m.start() - 12):m.start()], code[m.end():m.end() + 6]):
            return m.group(0)
        q = m.group("q")
        return q + tx.replace("\\", "\\\\").replace(q, "\\" + q) + q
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


def _sub_attrs(tag, cat):
    """A tag: its text attributes (title, placeholder...) translated; every other attribute's values kept as they are."""
    def one(m):
        if m.group("expr"):
            return _sub_literals(m.group("expr"), cat)
        name, q, val = m.group("name"), m.group("q"), m.group("val")
        if name in ATTRS:
            return f"{name}={q}{_sub_text(val, cat)}{q}"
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
            tok = _EXPR.sub(lambda e: _keep(e.group(0)), _sub_literals(tok, cat))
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
                resp.set_data(_sub_literals(body, cat))
                resp.headers["Cache-Control"] = "no-cache"
                resp.headers["Vary"] = "Cookie"
                resp.headers.pop("ETag", None)
        except Exception:  # noqa: BLE001  # nosec B110  # the English script is better than none
            pass
        return resp

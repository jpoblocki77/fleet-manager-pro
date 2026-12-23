"""Settings tools: search across every tab, "changed from default" markers with reset, export / import of the
company's settings as a JSON file (no licence or secret values) and a change history with Undo."""
import json
import re
import threading
import time

from flask import Blueprint, Response, abort, current_app, flash, redirect, request, url_for

from . import VERSION, db
from .auth import can, login_required, user

bp = Blueprint("settings_tools", __name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings_history (
    id INTEGER PRIMARY KEY, user_id INTEGER, key TEXT NOT NULL, old TEXT, new TEXT, source TEXT DEFAULT 'settings',
    created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_settings_history ON settings_history(created_at);
"""

# never exported, imported or shown in the clear: secrets, links with tokens in them, machine-specific or personal values
SECRET_RX = re.compile(r"token|secret|password|passw|webhook|licen[cs]e_key|api_key|_key$|vapid|contact|hosts", re.I)
MAX_IMPORT = 256 * 1024
TAB_RX = re.compile(r"\{%-?\s*(?:el)?if\s+tab\s*==\s*'(\w+)'")


def init():
    db.conn().executescript(SCHEMA)


def _fields():
    from .pages import SETTING_FIELDS
    return SETTING_FIELDS


def secret(key):
    kind = _fields().get(key, ("", None))[0]
    return kind == "url" or bool(SECRET_RX.search(key))


def exportable():
    return [k for k in _fields() if not secret(k)]


def shown(key, value):
    """A history value as the page shows it: secrets never appear."""
    if secret(key):
        return "(set)" if value else "(empty)"
    return value if value is not None else ""


def _same(a, b):
    if a == b:
        return True
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        return False


def changed_keys(settings=None):
    """Settings on the page that differ from Fleet Manager Pro's defaults."""
    s = settings if settings is not None else db.all_settings()
    out = []
    for k in _fields():
        if k in db.DEFAULT_SETTINGS and k in s and not _same(s[k], db.DEFAULT_SETTINGS[k]):
            out.append(k)
    return out


def clean(key, v):
    """An imported value checked the same way the Settings form checks it; None when it isn't acceptable."""
    kind, arg = _fields()[key]
    if isinstance(v, bool):
        v = "1" if v else "0"
    if isinstance(v, (int, float)):
        v = repr(v) if isinstance(v, float) else str(v)
    if not isinstance(v, str):
        return None
    v = v.strip()
    if kind == "bool":
        return v if v in ("0", "1") else None
    if kind == "num":
        try:
            f = float(v)
        except ValueError:
            return None
        if f != f or f in (float("inf"), float("-inf")):
            return None
        return str(max(arg[0], min(arg[1], f)))
    if kind == "choice":
        return v if v in arg else None
    if kind == "color":
        return v if (v == "" or re.fullmatch(r"#[0-9a-fA-F]{6}", v)) else None
    if kind == "str":
        v = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", v)
        return v[:arg]
    return None                                   # url / hosts: never imported


def record(uid, before, source="settings"):
    """Log every setting that changed since `before` (a dict of the old values)."""
    after = db.all_settings()
    now = time.time()
    n = 0
    for k in list(_fields()) + ["telemetry_user_id"]:
        old, new = before.get(k), after.get(k)
        if old is None and new is None:
            continue
        if not _same(old, new):
            db.insert("settings_history", user_id=uid, key=k, old=old, new=new, source=source, created_at=now)
            n += 1
    return n


# ---------------------------------------------------------------- search index
_index = {"mtime": None, "items": []}
_index_lock = threading.Lock()


def _strip(html):
    html = re.sub(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", " ", html, flags=re.S)
    html = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", html).replace("&amp;", "&").replace("&nbsp;", " ").strip(" :")


def search_index():
    """[{tab, key, label}] for every setting and heading on the Settings page, read from the template itself."""
    env = current_app.jinja_env
    try:
        src = env.loader.get_source(env, "settings.html")[0]
    except Exception:                       # noqa: BLE001  no index is better than a broken Settings page
        return []
    mtime = hash(src)
    with _index_lock:
        if _index["mtime"] == mtime:
            return _index["items"]
        fields = _fields()
        items, seen = [], set()
        marks = [(m.start(), m.group(1)) for m in TAB_RX.finditer(src)]
        for i, (start, tab) in enumerate(marks):
            block = src[start: marks[i + 1][0] if i + 1 < len(marks) else len(src)]
            for m in re.finditer(r"check\('(\w+)',\s*'((?:[^'\\]|\\.)*)'", block):
                if (tab, m.group(1)) not in seen:
                    seen.add((tab, m.group(1)))
                    items.append({"tab": tab, "key": m.group(1), "label": _strip(m.group(2))})
            for m in re.finditer(r'name="(\w+)"', block):
                key = m.group(1)
                if key not in fields or (tab, key) in seen:
                    continue
                before = block[max(0, m.start() - 600): m.start()]
                lab = before.rfind("<label")
                if lab < 0:
                    continue
                end = before.find("</label>", lab)
                raw = before[lab: end if end > 0 else None].split(">", 1)[-1]
                text = _strip(raw)
                if not text and re.search(r"\buf\." + key + r"\.label\b", raw):
                    text = "@units"                 # a label in the viewer's units: filled in by view()
                if text:
                    seen.add((tab, key))
                    items.append({"tab": tab, "key": key, "label": text[:90]})
            for m in re.finditer(r"<h[23][^>]*>(.*?)</h[23]>", block, re.S):
                text = _strip(m.group(1))
                if text and ("h", tab, text) not in seen:
                    seen.add(("h", tab, text))
                    items.append({"tab": tab, "key": "", "label": text[:90]})
        _index.update(mtime=mtime, items=items)
        return items


TAB_NAMES = {"company": "Company", "economy": "Economy", "telemetry": "Telemetry", "autostart": "Auto start",
             "compliance": "Compliance", "integrations": "Discord", "recruitment": "Recruitment", "roles": "Roles",
             "about": "About", "audit": "Audit log", "history": "Changes & backup", "data": "Clear data"}


def view(tab):
    """What settings.html needs for the tools."""
    from .pages import UNIT_SETTINGS
    from .auth import current_units
    s = db.all_settings()
    hidden = {"data", "autostart"} if not can("owner") else set()
    imp = current_units() == "imperial"
    index = [dict(i, label=UNIT_SETTINGS[i["key"]][2 if imp else 3]) if i["label"] == "@units" else i
             for i in search_index() if i["tab"] not in hidden and (i["label"] != "@units" or i["key"] in UNIT_SETTINGS)]
    changed = changed_keys(s)
    key_tab, labels = {}, {}
    for i in index:
        if i["key"]:
            key_tab.setdefault(i["key"], i["tab"])
            labels.setdefault(i["key"], i["label"])
    here = {i["key"] for i in index if i["tab"] == tab and i["key"]}
    hist = None
    if tab == "history":
        hist = [dict(r, old_shown=shown(r["key"], r["old"]), new_shown=shown(r["key"], r["new"]))
                for r in db.q("""SELECT h.*, u.display_name FROM settings_history h LEFT JOIN users u ON u.id=h.user_id
                                 ORDER BY h.created_at DESC, h.id DESC LIMIT 200""")]
    return {"index": index, "changed": changed, "changed_here": [k for k in changed if k in here],
            "defaults": {k: db.DEFAULT_SETTINGS[k] for k in changed if not secret(k) and k not in UNIT_SETTINGS},
            "tab_names": {k: v for k, v in TAB_NAMES.items() if k not in hidden},
            "key_tab": key_tab, "labels": labels, "history": hist}


# ---------------------------------------------------------------- routes
@bp.route("/settings/reset", methods=["POST"])
@login_required(role="admin")
def reset():
    keys = [k for k in request.form.getlist("key") if k in _fields() and k in db.DEFAULT_SETTINGS]
    section = request.form.get("section", "")
    if not keys:
        flash("Nothing to reset.", "error")
        return redirect(url_for("pages.settings", tab=section or None))
    before = db.all_settings()
    for k in keys:
        db.set_setting(k, db.DEFAULT_SETTINGS[k])
    n = record(user()["id"], before, "reset")
    db.audit(user()["id"], "settings reset", ", ".join(keys)[:500])
    flash(f"Reset {n} setting{'s' if n != 1 else ''} to the default." if n else "Those were already the default.", "success")
    return redirect(url_for("pages.settings", tab=section or None))


@bp.route("/settings/export")
@login_required(role="admin")
def export():
    s = db.all_settings()
    data = {"app": "Fleet Manager Pro", "kind": "settings", "version": VERSION, "exported_at": int(time.time()),
            "settings": {k: s[k] for k in exportable() if k in s}}
    db.audit(user()["id"], "settings export", f"{len(data['settings'])} settings")
    name = "fleet-manager-settings-" + time.strftime("%Y-%m-%d") + ".json"
    return Response(json.dumps(data, indent=2, sort_keys=True), mimetype="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@bp.route("/settings/import", methods=["POST"])
@login_required(role="admin")
def import_():
    f = request.files.get("file")
    raw = f.read(MAX_IMPORT + 1) if f else b""
    if not raw:
        flash("Choose a settings file to import.", "error")
        return redirect(url_for("pages.settings", tab="history"))
    if len(raw) > MAX_IMPORT:
        flash("That file is too big to be a settings file.", "error")
        return redirect(url_for("pages.settings", tab="history"))
    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        flash("That isn't a Fleet Manager Pro settings file.", "error")
        return redirect(url_for("pages.settings", tab="history"))
    vals = data.get("settings") if isinstance(data, dict) and data.get("kind") == "settings" else None
    if not isinstance(vals, dict):
        flash("That isn't a Fleet Manager Pro settings file.", "error")
        return redirect(url_for("pages.settings", tab="history"))
    allowed = set(exportable())
    before = db.all_settings()
    skipped = 0
    for k, v in list(vals.items())[:2000]:
        if k not in allowed:
            skipped += 1
            continue
        c = clean(k, v)
        if c is None:
            skipped += 1
            continue
        if not _same(before.get(k), c):
            db.set_setting(k, c)
    n = record(user()["id"], before, "import")
    db.audit(user()["id"], "settings import", f"{n} changed, {skipped} left out")
    flash(f"Imported: {n} setting{'s' if n != 1 else ''} changed"
          + (f", {skipped} left out (unknown, secret or not valid)" if skipped else "") + ".", "success")
    return redirect(url_for("pages.settings", tab="history"))


@bp.route("/settings/history/<int:hid>/undo", methods=["POST"])
@login_required(role="admin")
def undo(hid):
    h = db.one("SELECT * FROM settings_history WHERE id=?", (hid,))
    if not h:
        abort(404)
    if h["key"] not in _fields() and h["key"] != "telemetry_user_id":
        abort(400)
    before = db.all_settings()
    if h["old"] is None:
        db.ex("DELETE FROM settings WHERE key=?", (h["key"],))
    else:
        db.set_setting(h["key"], h["old"])
    n = record(user()["id"], before, "undo")
    db.audit(user()["id"], "settings undo", f"#{hid} {h['key']}")
    flash(f"Undone: {h['key']} is back to {shown(h['key'], h['old']) or '(empty)'}." if n else "That setting already has that value.",
          "success")
    return redirect(url_for("pages.settings", tab="history"))

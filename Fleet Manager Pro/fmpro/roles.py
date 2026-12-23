"""Custom roles: a company's own role names on top of the built-in levels.

A custom role has a name, a colour, a description and an optional default pay rate, and borrows the permissions of
one built-in level (Trainee, Driver, Dispatcher or Manager). A member who has one keeps that level in users.role, so
every permission check in the app works exactly as before; users.custom_role_id only changes the name shown and the
pay rate used when the member has no rate of their own.

Only the Owner makes, edits or hands out roles on the Manager level (the same rule as the built-in Manager role).
Deleting a role puts its members back on the built-in name of the same level.

The built-in roles (Trainee, Driver, Dispatcher, Manager, Owner) can have a colour and a default pay rate too, kept in
the settings role_color_<role> and role_pay_<role> (per km; blank = none). Pay comes from the member's own rate, then
their custom role's, then their built-in role's, then the company's.
"""
import logging
import re
import time

from flask import Blueprint, abort, flash, g, redirect, request, url_for

from . import db, perms
from . import units as U
from .auth import DEFAULT_ROLE_LABELS, ROLE_LABELS, ROLES, can, login_required, user

log = logging.getLogger(__name__)
bp = Blueprint("roles", __name__)

BASES = ["trainee", "driver", "dispatcher", "admin"]       # never owner
MAX_ROLES = 30

SCHEMA = """
CREATE TABLE IF NOT EXISTS custom_roles (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE COLLATE NOCASE, base TEXT NOT NULL,
    color TEXT DEFAULT '#2a5592', description TEXT DEFAULT '', pay_per_km REAL, created_at REAL);
"""


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    if "custom_role_id" not in {r[1] for r in c.execute("PRAGMA table_info(users)")}:
        c.execute("ALTER TABLE users ADD COLUMN custom_role_id INTEGER")
    c.commit()


def all_roles():
    """Every custom role, by level then name, with how many members have it."""
    rows = db.q("""SELECT r.*, (SELECT COUNT(*) FROM users u WHERE u.custom_role_id=r.id AND u.status!='removed') members
                   FROM custom_roles r ORDER BY r.name COLLATE NOCASE""")
    rows.sort(key=lambda r: (BASES.index(r["base"]) if r["base"] in BASES else 0, r["name"].lower()))
    return rows


def _by_id():
    """{id: role} for this request (the drivers list asks once per member)."""
    try:
        if "custom_roles" not in g:
            g.custom_roles = {r["id"]: r for r in db.q("SELECT * FROM custom_roles")}
        return g.custom_roles
    except RuntimeError:                                  # outside a request (telemetry, Discord bot)
        return {r["id"]: r for r in db.q("SELECT * FROM custom_roles")}


def get(rid):
    return _by_id().get(rid) if rid else None


def _role_of(u):
    if not u:
        return None
    r = get(u.get("custom_role_id") if hasattr(u, "get") else None)
    return r if r and r["base"] == u.get("role") else None       # a stale link never shows a wrong name


def label(u):
    """The name shown for a member: their custom role's, else the built-in one."""
    if not u:
        return ""
    r = _role_of(u)
    return r["name"] if r else ROLE_LABELS.get(u.get("role"), u.get("role") or "")


BUILTIN = ["trainee", "driver", "dispatcher", "admin", "owner"]


def builtin_color(role):
    c = db.setting(f"role_color_{role}", "") or ""
    return c if re.fullmatch(r"#[0-9a-fA-F]{6}", c) else ""


def builtin_pay(role):
    """A built-in role's default pay per km, or None."""
    v = db.setting(f"role_pay_{role}", "") or ""
    try:
        f = float(v)
    except ValueError:
        return None
    return f if f == f and 0 <= f <= 100 else None


def builtins():
    """The built-in roles with their colour, pay and member count, for the Roles settings tab."""
    out = []
    for b in BUILTIN:
        n = db.val("SELECT COUNT(*) FROM users WHERE role=? AND status!='removed'", (b,), 0)
        out.append(dict(role=b, name=ROLE_LABELS.get(b, b), default_name=DEFAULT_ROLE_LABELS[b], color=builtin_color(b), pay_per_km=builtin_pay(b),
                        members=n))
    return out


def color(u):
    r = _role_of(u)
    if r:
        return r["color"]
    return builtin_color(u.get("role")) if u else ""


def pay_rate(uid):
    """Pay per km for a driver: their own rate, else their custom role's, else the company's."""
    u = db.one("SELECT pay_per_km, custom_role_id, role FROM users WHERE id=?", (uid,)) if uid else None
    if u and u["pay_per_km"] is not None:
        return u["pay_per_km"]
    r = db.one("SELECT pay_per_km, base FROM custom_roles WHERE id=?", (u["custom_role_id"],)) \
        if u and u["custom_role_id"] else None
    if r and r["pay_per_km"] is not None and r["base"] == u["role"]:
        return r["pay_per_km"]
    b = builtin_pay(u["role"]) if u else None
    if b is not None:
        return b
    return db.setting_f("driver_pay_per_km", 0.4)


def choices(for_admin_level):
    """(value, label) pairs for a role picker: built-in levels then custom roles ('c<id>')."""
    out = [(r, ROLE_LABELS[r]) for r in BASES if r != "admin" or for_admin_level]
    out += [(f"c{r['id']}", f"{r['name']} ({ROLE_LABELS[r['base']]})") for r in all_roles()
            if r["base"] != "admin" or for_admin_level]
    return out


def resolve(value, allow_admin):
    """A picker's value -> (role, custom_role_id), or None when it isn't allowed."""
    value = (value or "").strip()
    if value in BASES:
        return None if value == "admin" and not allow_admin else (value, None)
    if re.fullmatch(r"c\d{1,9}", value):
        r = db.one("SELECT id, base FROM custom_roles WHERE id=?", (int(value[1:]),))
        if r and r["base"] in BASES and (r["base"] != "admin" or allow_admin):
            return r["base"], r["id"]
    return None


def picked(u):
    """The picker value for a member."""
    r = _role_of(u)
    return f"c{r['id']}" if r else u.get("role")


def _pay(rate, units, old_pay):
    """A typed pay rate -> (per km or None, error)."""
    rate = (rate or "").strip()
    if not rate:
        return None, None
    try:
        pay = float(rate)
    except ValueError:
        return None, "Pay must be a number."
    if pay != pay or not 0 <= pay <= 1000:
        return None, "Pay must be between 0 and 1000."
    if units == "imperial":                                   # typed per mile; stored per km
        shown = round(U.rate_val(old_pay, "imperial"), 2) if old_pay is not None else None
        pay = old_pay if shown is not None and abs(pay - shown) < 1e-9 else U.rate_from(pay, "imperial")
    return min(100.0, pay), None


def _clean(form, me_owner, old_pay=None):
    name = (form.get("name") or "").strip()[:32]
    base = form.get("base", "")
    col = form.get("color", "")
    desc = (form.get("description") or "").strip()[:200]
    rate = (form.get("pay_per_km") or "").strip()
    if not 2 <= len(name) <= 32 or not re.fullmatch(r"[\w .&'()/-]+", name):
        return None, "Role name: 2-32 letters, numbers, spaces and . & ' ( ) / -"
    if name.lower() in {v.lower() for v in ROLE_LABELS.values()} | set(ROLES) | \
            {v.lower() for v in DEFAULT_ROLE_LABELS.values()}:
        return None, f"{name} is a built-in role name."
    if base not in BASES:
        return None, "Pick the level the role is on."
    if base == "admin" and not me_owner:
        return None, "Only the Owner can make a role on the Manager level."
    pay, err = _pay(rate, form.get("units"), old_pay)
    if err:
        return None, err
    return dict(name=name, base=base, color=col if re.fullmatch(r"#[0-9a-fA-F]{6}", col) else "#2a5592",
                description=desc, pay_per_km=pay), None


@bp.route("/roles", methods=["POST"])
@login_required(role="admin")
def save():
    me = user()
    owner = me["role"] == "owner"
    back = redirect(url_for("pages.settings", tab="roles"))
    f = request.form
    rid = int(f["id"]) if f.get("id", "").isdecimal() else None
    old = db.one("SELECT * FROM custom_roles WHERE id=?", (rid,)) if rid else None
    if rid and not old:
        abort(404)
    if old and old["base"] == "admin" and not owner:
        abort(403)
    if f.get("delete") and old:
        n = db.val("SELECT COUNT(*) FROM users WHERE custom_role_id=?", (rid,), 0)
        db.ex("UPDATE users SET custom_role_id=NULL WHERE custom_role_id=?", (rid,))
        db.ex("DELETE FROM custom_roles WHERE id=?", (rid,))
        db.audit(me["id"], "delete role", f"{old['name']} ({n} member(s) back to {ROLE_LABELS[old['base']]})")
        flash(f"{old['name']} deleted. {n} member(s) now show as {ROLE_LABELS[old['base']]}.", "success")
        return back
    vals, err = _clean(f, owner, old["pay_per_km"] if old else None)
    if err:
        flash(err, "error")
        return back
    clash = db.val("SELECT id FROM custom_roles WHERE name=? COLLATE NOCASE", (vals["name"],))
    if clash and clash != rid:
        flash(f"There's already a role called {vals['name']}.", "error")
        return back
    if old:
        c = db.conn()
        with c:                                                       # the role and its members change together
            c.execute("UPDATE custom_roles SET name=?, base=?, color=?, description=?, pay_per_km=? WHERE id=?",
                      (vals["name"], vals["base"], vals["color"], vals["description"], vals["pay_per_km"], rid))
            moved = 0
            if vals["base"] != old["base"]:
                moved = c.execute("UPDATE users SET role=? WHERE custom_role_id=? AND role!='owner' AND status!='removed'",
                                  (vals["base"], rid)).rowcount
        db.audit(me["id"], "edit role", f"{vals['name']}" + (f": level {ROLE_LABELS[old['base']]} -> "
                                                              f"{ROLE_LABELS[vals['base']]} ({moved} member(s))"
                                                              if vals["base"] != old["base"] else ""))
        flash(f"{vals['name']} saved." + (f" {moved} member(s) moved to the {ROLE_LABELS[vals['base']]} level."
                                          if vals["base"] != old["base"] else ""), "success")
    else:
        if db.val("SELECT COUNT(*) FROM custom_roles", default=0) >= MAX_ROLES:
            flash(f"A company can have up to {MAX_ROLES} custom roles.", "error")
            return back
        db.insert("custom_roles", created_at=time.time(), **vals)
        db.audit(me["id"], "add role", f"{vals['name']} on {ROLE_LABELS[vals['base']]}")
        flash(f"{vals['name']} added.", "success")
    return back


def _builtin_name(b, raw, form):
    """The new name for built-in role b from the form: blank puts the standard name back. It must not clash with
    another built-in role's name (as it will be after this save) or a custom role's."""
    if raw is None:
        return ROLE_LABELS[b], None
    name = " ".join(raw.split())[:32] or DEFAULT_ROLE_LABELS[b]
    if not 2 <= len(name) <= 32 or not re.fullmatch(r"[\w .&'()/-]+", name):
        return None, f"{DEFAULT_ROLE_LABELS[b]} name: 2-32 letters, numbers, spaces and . & ' ( ) / -"
    for o in BUILTIN:
        if o == b:
            continue
        other = " ".join((form.get(f"name_{o}") or "").split())[:32] if f"name_{o}" in form else ROLE_LABELS[o]
        if name.lower() == (other or DEFAULT_ROLE_LABELS[o]).lower():
            return None, f"{name} is already the name of another built-in role."
    if any(name.lower() == r["name"].lower() for r in all_roles()):
        return None, f"{name} is already a custom role's name."
    return name, None


@bp.route("/roles/builtin", methods=["POST"])
@login_required(role="admin")
def save_builtin():
    """Name, colour and default pay for the built-in roles. Manager and Owner are the Owner's to change."""
    me = user()
    owner = me["role"] == "owner"
    f = request.form
    changed = []
    for b in BUILTIN:
        if b in ("admin", "owner") and not owner:
            continue
        if f"present_{b}" not in f:
            continue
        name, err = _builtin_name(b, f.get(f"name_{b}"), f)
        if err:
            flash(err, "error")
            return redirect(url_for("pages.settings", tab="roles"))
        col = f.get(f"color_{b}", "") if f.get(f"use_color_{b}") else ""
        col = col if re.fullmatch(r"#[0-9a-fA-F]{6}", col) else ""
        pay, err = _pay(f.get(f"pay_{b}"), f.get("units"), builtin_pay(b))
        if err:
            flash(f"{ROLE_LABELS.get(b, b)}: {err}", "error")
            return redirect(url_for("pages.settings", tab="roles"))
        old_name = ROLE_LABELS[b]
        if name != old_name:
            db.set_setting(f"role_name_{b}", "" if name == DEFAULT_ROLE_LABELS[b] else name)
            changed.append(f"{old_name} renamed {name}")
        if col != builtin_color(b) or pay != builtin_pay(b):
            db.set_setting(f"role_color_{b}", col)
            db.set_setting(f"role_pay_{b}", "" if pay is None else repr(pay))
            changed.append(ROLE_LABELS.get(b, b))
    if changed:
        db.audit(me["id"], "edit built-in roles", ", ".join(changed))
        flash("Saved: " + ", ".join(changed) + ".", "success")
    else:
        flash("Nothing changed.", "success")
    return redirect(url_for("pages.settings", tab="roles"))


@bp.route("/roles/permissions", methods=["POST"])
@login_required(role="owner")
def save_permissions():
    """The Owner's grid: which roles may do each Manager job (perms.py)."""
    changed = perms.save(request.form)
    if changed:
        db.audit(user()["id"], "edit role permissions", ", ".join(changed))
        flash("Saved: " + ", ".join(changed) + ".", "success")
    else:
        flash("Nothing changed.", "success")
    return redirect(url_for("pages.settings", tab="roles") + "#permissions")


@bp.route("/roles/permissions/preset", methods=["POST"])
@login_required(role="owner")
def permission_preset():
    """Fill one role's column of the grid from a preset or another role (perms.apply_preset)."""
    role, preset = request.form.get("role", ""), request.form.get("preset", "")
    changed = perms.apply_preset(role, preset)
    if changed is None:
        abort(400)
    if changed:
        what = (f"a copy of {ROLE_LABELS.get(preset[5:], preset[5:])}" if preset.startswith("copy:")
                else f"the {perms.PRESETS[preset][0]} preset")
        db.audit(user()["id"], "edit role permissions", f"{role}: {preset}")
        flash(f"{ROLE_LABELS.get(role, role)} now has {what}: changed " + ", ".join(changed) + ".", "success")
    else:
        flash("Nothing changed.", "success")
    return redirect(url_for("pages.settings", tab="roles") + "#permissions")


def install(app):
    app.jinja_env.globals.update(role_label=label, role_color=color, custom_roles=all_roles,
                                 role_choices=choices, role_picked=picked, builtin_roles=builtins,
                                 member_pay_rate=pay_rate, perm=perms.has, perm_grid=perms.grid,
                                 perm_presets=perms.PRESETS)
